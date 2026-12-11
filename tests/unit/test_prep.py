import pathlib

import pytest

from click.testing import CliRunner
from orjson import orjson

from fhir_aggregator_submission import prep


@pytest.fixture
def tcga_path():
    return "tests/fixtures/TCGA-KIRC/META"


def test_tcga(tcga_path, tmp_path):
    if not pathlib.Path(tcga_path).exists():
        pytest.skip("TCGA data not found")
    else:
        runner = CliRunner()
        args = f"prep {tcga_path} {tmp_path} --transformers part-of,vocabulary,validate --fhir-version R4".split()
        print(args)
        result = runner.invoke(prep.cli, args)
        assert result.exit_code == 0, result.output
        vocabulary_observations = []
        with open(tmp_path / "Observation.ndjson", "r") as f:
            for line in f.readlines():
                observation = orjson.loads(line)
                if observation["code"]["coding"][0]["code"] == "vocabulary":
                    vocabulary_observations.append(observation)
        assert len(vocabulary_observations) == 2
        assert sum([len(_['component']) for _ in vocabulary_observations]) == 232


def _doc(doc_id, subject, profile=None):
    content = {"attachment": {"url": f"file:///{doc_id}.fastq.gz"}}
    if profile:
        content["profile"] = [profile]
    return {
        "resourceType": "DocumentReference",
        "id": doc_id,
        "status": "current",
        "subject": {"reference": subject},
        "content": [content],
        "identifier": [{"system": "https://data.humantumoratlas.org", "value": doc_id}],
        "extension": [
            {
                "url": "http://fhir-aggregator.org/fhir/StructureDefinition/part-of-study",
                "valueReference": {"reference": "ResearchStudy/rs1"},
            }
        ],
    }


def test_r4_keeps_drs_uri_as_identifier():
    drs = "dg.4DFC/00000000-0000-0000-0000-000000000001"
    docs = [
        _doc("d1", "Specimen/s1", {"valueUri": drs}),
        _doc("d2", "Specimen/s1", {"valueCoding": {"system": "https://gdc.cancer.gov/data_format", "code": "BAM"}}),
    ]
    prep.create_assay_refactor_docs("a1", "Patient/p1", ["Specimen/s1"], docs, "rs1", "R4")
    assert all("profile" not in d["content"][0] for d in docs)
    assert {"system": prep.DRS_IDENTIFIER_SYSTEM, "value": drs} in docs[0]["identifier"]
    assert len(docs[0]["identifier"]) == 2
    assert len(docs[1]["identifier"]) == 1


def test_assays_with_groups_and_specimen_subjects(tmp_path):
    specimens = [
        {"resourceType": "Specimen", "id": s, "subject": {"reference": f"Patient/{p}"}}
        for s, p in [("s1", "p1"), ("s2", "p2")]
    ]
    group = {
        "resourceType": "Group",
        "id": "g1",
        "member": [{"entity": {"reference": "Specimen/s1"}}, {"entity": {"reference": "Specimen/s2"}}],
        "extension": _doc("x", "Patient/x")["extension"],
    }
    docs = [
        _doc("d1", "Specimen/s1", {"valueUri": "dg.4DFC/00000000-0000-0000-0000-000000000001"}),
        _doc("d2", "Group/g1"),
    ]
    for name, rows in [("Specimen", specimens), ("Group", [group]), ("DocumentReference", docs)]:
        (tmp_path / f"{name}.ndjson").write_bytes(b"\n".join(orjson.dumps(r) for r in rows) + b"\n")
    out = list(prep.create_assays("R4", tmp_path))
    out_docs = {r["id"]: r for r in out if r["resourceType"] == "DocumentReference"}
    assert all(d["subject"]["reference"].startswith("Patient/") for d in out_docs.values())
    assert any(i["system"] == prep.DRS_IDENTIFIER_SYSTEM for i in out_docs["d1"]["identifier"])
    assert sum(r["resourceType"] == "ServiceRequest" for r in out) == 2
