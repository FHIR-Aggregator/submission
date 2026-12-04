import datetime
import json
import os
import sys
from urllib.parse import urlparse

import click
import requests
import yaml
from halo import Halo

from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception


FHIR_BASE = os.getenv("FHIR_BASE", "http://localhost:8080/fhir")

# Bundle.total is NOT a count on every server. The Google Cloud Healthcare API
# returns an estimate until the last page, ignores _total=accurate, and the value
# changes from call to call (Patient: 157,017 / 164,752 / 172,975 on 2026-12-02,
# against 212,420 actual). Only exhaustive pagination gives a count.
ESTIMATE_WARNING = (
    "WARNING: Bundle.total is a server-side search estimate, not a resource count. "
    "Use `count-resources` (exhaustive pagination) for reportable numbers."
)


@click.group()
def cli():
    pass


def is_retryable(exception):
    """Retry on connection errors, timeouts, 429 and 5xx; never on other 4xx."""
    if not isinstance(exception, requests.exceptions.RequestException):
        return False
    response = getattr(exception, "response", None)
    if response is None:
        return True
    return response.status_code == 429 or response.status_code >= 500


@retry(
    stop=stop_after_attempt(8),
    wait=wait_exponential(multiplier=1, min=4, max=120),
    retry=retry_if_exception(is_retryable),
    reraise=True,
)
def make_request(url, headers=None):
    response = requests.get(url, headers=headers, timeout=300)
    response.raise_for_status()
    return response


def _same_host(url, fhir_url):
    """Some proxies leak the backend host in Bundle.link[next]; keep paging on the proxy."""
    p, base = urlparse(url), urlparse(fhir_url)
    if p.netloc == base.netloc:
        return url
    resource_type = p.path.rstrip("/").split("/")[-1]
    return f"{fhir_url}{resource_type}?{p.query}"


def count_by_pagination(fhir_url, resource_type, page_size=1000, spinner=None):
    """Exact count: follow every next link, count unique Resource.id values."""
    ids = set()
    pages = 0
    url = f"{fhir_url}{resource_type}?_elements=id&_count={page_size}"
    while url:
        bundle = make_request(url, headers={"Accept": "application/fhir+json"}).json()
        pages += 1
        for entry in bundle.get("entry", []):
            resource = entry.get("resource", {})
            if resource.get("resourceType") == resource_type and resource.get("id"):
                ids.add(resource["id"])
        nxt = [l["url"] for l in bundle.get("link", []) if l.get("relation") == "next"]
        url = _same_host(nxt[0], fhir_url) if nxt else None
        if spinner is not None:
            spinner.text = f"Counting {resource_type}: {len(ids):,} ({pages} pages)"
    return len(ids), pages


def search_total_estimate(fhir_url, resource_type):
    """Bundle.total as the server reports it. An estimate on some servers - see ESTIMATE_WARNING."""
    response = make_request(
        f"{fhir_url}{resource_type}?_count=0&_total=accurate",
        headers={"Accept": "application/fhir+json"},
    )
    return response.json().get("total")


@cli.command()
@click.option(
    "--fhir-url",
    "-u",
    default=FHIR_BASE,
    help="Base URL of the FHIR service (e.g., 'https://fhir.example.com').",
)
def get_resource_counts(fhir_url):
    """
    Counts from `get-resource-counts`.
    """
    try:
        # Validate the FHIR base URL
        if not fhir_url.endswith("/"):
            fhir_url += "/"

        # get-resource-counts
        # Send GET request to FHIR service
        response = requests.get(f"{fhir_url}$get-resource-counts")
        if response.status_code == 200:
            metadata = response.json()
            yaml_metadata = yaml.dump(metadata, default_flow_style=False)
            print(yaml_metadata)
        else:
            click.echo(f"Failed with status {response.status_code}: {response.text}")

    except Exception as e:
        click.echo(f"Error: {e}")


@cli.command()
@click.option(
    "--fhir-url",
    "-u",
    default=FHIR_BASE,
    help="Base URL of the FHIR service (e.g., 'https://fhir.example.com').",
)
@click.option(
    "--resource-type",
    "-r",
    multiple=True,
    help="Count only these resource types (repeatable). Default: every type in the CapabilityStatement.",
)
@click.option(
    "--include-estimates",
    is_flag=True,
    default=False,
    help="Also record the server's Bundle.total next to each count, labelled as an estimate.",
)
def count_resources(fhir_url, resource_type, include_estimates):
    """
    Exact resource counts by exhaustive pagination (unique Resource.id per type).

    Never reports Bundle.total as a count. With --include-estimates the server's
    search total is recorded separately, under `estimated_total`, for comparison.
    """
    if not fhir_url.endswith("/"):
        fhir_url += "/"
    started = datetime.datetime.now(datetime.timezone.utc)
    output = {
        "method": "exhaustive-pagination, unique Resource.id per type",
        "fhir_url": fhir_url,
        "started_at": started.isoformat(timespec="seconds"),
        "resources": {},
    }
    if include_estimates:
        output["estimated_total_note"] = ESTIMATE_WARNING
    failed = []
    with Halo(text="Querying", spinner="line", placement="right", color="white", stream=sys.stderr) as spinner:
        if resource_type:
            resource_types = list(resource_type)
        else:
            spinner.text = "Querying metadata"
            metadata = make_request(f"{fhir_url}metadata", headers={"Accept": "application/fhir+json"}).json()
            resource_types = [
                _["type"] for _ in metadata["rest"][0]["resource"] if _["type"] not in ["DomainResource", "Resource"]
            ]
        for rt in resource_types:
            try:
                count, pages = count_by_pagination(fhir_url, rt, spinner=spinner)
            except requests.exceptions.RequestException as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                failed.append({"resource_type": rt, "status": status, "error": str(e)[:300]})
                continue
            if count == 0:
                continue
            entry = {"count": count, "pages": pages}
            if include_estimates:
                entry["estimated_total"] = search_total_estimate(fhir_url, rt)
            output["resources"][rt] = entry
    output["finished_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    output["total_resources"] = sum(v["count"] for v in output["resources"].values())
    if failed:
        output["failed"] = failed
    print(yaml.dump(output, default_flow_style=False, sort_keys=False))
    if failed:
        click.echo(f"ERROR: {len(failed)} resource type(s) could not be counted; totals are incomplete.", file=sys.stderr)
        sys.exit(1)


@cli.command(name="count-resources-estimated")
@click.option(
    "--fhir-url",
    "-u",
    default=FHIR_BASE,
    help="Base URL of the FHIR service (e.g., 'https://fhir.example.com').",
)
def count_resources_estimated(fhir_url):
    """
    ORIGINAL implementation (Jan-Feb 2025), kept for provenance.

    Reports Bundle.total from `?_count=0&_total=accurate`. On the Google Cloud
    Healthcare API this is an ESTIMATE, not a count. Do not report these numbers.
    """
    click.echo(ESTIMATE_WARNING, file=sys.stderr)
    try:
        # Validate the FHIR base URL
        if not fhir_url.endswith("/"):
            fhir_url += "/"

        # Send GET request to FHIR service
        output = {"resources": {}}
        resources = output["resources"]
        with Halo(
            text="Querying",
            spinner="line",
            placement="right",
            color="white",
            stream=sys.stderr,
        ) as spinner:
            spinner.text = f"Querying metadata"
            response = make_request(f"{fhir_url}metadata")
            if response.status_code == 200:
                metadata = response.json()
                resource_types = [
                    _["type"]
                    for _ in metadata["rest"][0]["resource"]
                    if _["type"] not in ["DomainResource", "Resource"]
                ]
                for resource_type in resource_types:
                    spinner.text = f"Querying {resource_type}"
                    response = make_request(
                        f"{fhir_url}{resource_type}?_count=0&_total=accurate"
                    )
                    if response.status_code == 200:
                        total = response.json().get("total")
                        if total:
                            resources[resource_type] = total
                    else:
                        click.echo(
                            f"Failed with status {response.status_code}: {response.text}",
                            file=sys.stderr,
                        )
                        break
            else:
                click.echo(
                    f"Failed with status {response.status_code}: {response.text}",
                    file=sys.stderr,
                )
        # write output as yaml
        yaml_output = yaml.dump(output, default_flow_style=False)
        print(yaml_output)
    except Exception as e:
        click.echo(f"Error: {e}")


@cli.command()
@click.option(
    "--fhir-url",
    "-u",
    default=FHIR_BASE,
    help="Base URL of the FHIR service (e.g., 'https://fhir.example.com').",
)
@click.argument("resource_type", required=True)
def summarize(fhir_url, resource_type):
    """
    List Summary information for resource

    \b
    RESOURCE_TYPE: The type of FHIR resource to summarize.
    """
    try:
        # Validate the FHIR base URL
        if not fhir_url.endswith("/"):
            fhir_url += "/"

        # Prepare headers
        headers = {
            "Content-Type": "application/json",
        }

        entries = []
        with Halo(
            text="Querying",
            spinner="line",
            placement="right",
            color="white",
            stream=sys.stderr,
        ) as spinner:
            spinner.text = f"Querying {resource_type}"
            response = make_request(
                f"{fhir_url}{resource_type}?_summary=summary", headers=headers
            )
            if response.status_code == 200:
                summary = response.json()
                entries = [_["resource"] for _ in summary["entry"]]
            else:
                click.echo(
                    f"Failed with status {response.status_code}: {response.text}",
                    file=sys.stderr,
                )
        yaml_summary = yaml.dump({"entry": entries}, default_flow_style=False)
        print(yaml_summary)

        for entry in entries:
            response = requests.get(
                f"{fhir_url}{resource_type}?_id={entry['id']}&", headers=headers
            )

    except Exception as e:
        click.echo(f"Error: {e}")


def fetch_all_patient_revincludes(fhir_url, headers, bundle):
    """Retrieve all the resources that refer to Patients"""
    patient_ids = [
        _["resource"]["id"]
        for _ in bundle["entry"]
        if _["resource"]["resourceType"] == "Patient"
    ]
    for patient_id in patient_ids:
        response = requests.get(
            f"{fhir_url}Patient/{patient_id}/$everything", headers=headers
        )
        if response.status_code == 200:
            patient_bundle = response.json()
            bundle["entry"].extend(
                [
                    _
                    for _ in patient_bundle["entry"]
                    if _["resource"]["resourceType"]
                    not in ["Patient", "ResearchSubject"]
                ]
            )
        else:
            click.echo(f"Failed with status {response.status_code}: {response.text}")


def fetch_all_specimen_revincludes(fhir_url, headers, bundle):
    """Retrieve all the resources that refer to Specimens in the bundle"""
    specimen_ids = [
        _["resource"]["id"]
        for _ in bundle["entry"]
        if _["resource"]["resourceType"] == "Specimen"
    ]
    for specimen_id in specimen_ids:
        response = requests.get(
            f"{fhir_url}Specimen/{specimen_id}/$everything", headers=headers
        )
        if response.status_code == 200:
            specimen_bundle = response.json()
            bundle["entry"].extend(
                [
                    _
                    for _ in specimen_bundle["entry"]
                    if _["resource"]["resourceType"]
                    not in ["Patient", "ResearchSubject"]
                ]
            )
        else:
            click.echo(f"Failed with status {response.status_code}: {response.text}")


@cli.command()
@click.option(
    "--fhir-url",
    "-u",
    default=FHIR_BASE,
    help="Base URL of the FHIR service (e.g., 'https://fhir.example.com').",
)
@click.option(
    "--auth-token",
    "-t",
    default=None,
    help="Optional authentication token for the FHIR service.",
)
@click.option("--identifier", "-i", default=None, help="ResearchStudy identifier.")
def fetch(fhir_url, auth_token, identifier):
    """
    Fetches all resources in a ResearchStudy from a FHIR service.
    """
    try:
        # Validate the FHIR base URL
        if not fhir_url.endswith("/"):
            fhir_url += "/"

        # Prepare headers
        headers = {
            "Content-Type": "application/json",
        }
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"

        # Send GET request to fetch all ResearchStudy resources
        response = requests.get(
            f"{fhir_url}ResearchStudy?identifier={identifier}&_revinclude=ResearchSubject:study&_include=ResearchSubject:subject",
            headers=headers,
        )
        if response.status_code == 200:
            # the bundle should have all ResearchStudy, ResearchSubject, and Patient resources
            bundle = response.json()

            # now fetch all the resources that refer to Patients
            fetch_all_patient_revincludes(fhir_url, headers, bundle)

            # now fetch all the resources that refer to Specimens
            fetch_all_specimen_revincludes(fhir_url, headers, bundle)

            # print the bundle
            click.echo(json.dumps(bundle, indent=2))
        else:
            click.echo(f"Failed with status {response.status_code}: {response.text}")

    except Exception as e:
        click.echo(f"Error: {e}")


if __name__ == "__main__":
    cli()
