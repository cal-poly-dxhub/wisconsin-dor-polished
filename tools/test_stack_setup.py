import json

import pytest
from botocore.exceptions import ClientError

from tools import stack_setup

WEB_APP = "https://dnew.cloudfront.net"


def test_origins_from_another_account_fail():
    problems = stack_setup.origin_problems(
        ["https://dold.cloudfront.net", stack_setup.LOCAL_DEV_ORIGIN], {"dnew.cloudfront.net"}, None
    )
    assert len(problems) == 1
    assert "dold.cloudfront.net" in problems[0]


def test_origins_missing_the_web_app_fail():
    problems = stack_setup.origin_problems(
        [stack_setup.LOCAL_DEV_ORIGIN], {"dnew.cloudfront.net"}, WEB_APP
    )
    assert problems and "set-origins" in problems[0]


def test_origins_for_this_account_pass():
    assert not stack_setup.origin_problems([WEB_APP], {"dnew.cloudfront.net"}, WEB_APP)
    # Empty means "any origin": allowed before the first deploy, reported as a warning.
    assert not stack_setup.origin_problems([], set(), None)


def test_write_cdk_context_keeps_other_keys(tmp_path, monkeypatch):
    cdk_json = tmp_path / "cdk.json"
    cdk_json.write_text(json.dumps({"app": "x", "context": {"neptuneGraphId": "g-old", "a": 1}}))
    monkeypatch.setattr(stack_setup, "CDK_JSON", cdk_json)
    stack_setup.write_cdk_context(neptuneGraphId="g-new")
    data = json.loads(cdk_json.read_text())
    assert data == {"app": "x", "context": {"neptuneGraphId": "g-new", "a": 1}}


class FakeGraphs:
    def __init__(self, graph=None, error=None):
        self.graph, self.error = graph, error

    def get_graph(self, graphIdentifier):
        if self.error:
            raise ClientError({"Error": {"Code": self.error, "Message": ""}}, "GetGraph")
        return self.graph


@pytest.mark.parametrize(
    ("fake", "failures"),
    [
        (FakeGraphs(error="ResourceNotFoundException"), 1),
        (FakeGraphs({"status": "AVAILABLE", "vectorSearchConfiguration": {"dimension": 768}}), 1),
        (FakeGraphs({"status": "CREATING", "vectorSearchConfiguration": {"dimension": 1024}}), 1),
        (
            FakeGraphs(
                {
                    "status": "AVAILABLE",
                    "provisionedMemory": 32,
                    "vectorSearchConfiguration": {"dimension": 1024},
                }
            ),
            0,
        ),
    ],
)
def test_check_graph(monkeypatch, fake, failures):
    monkeypatch.setattr(stack_setup, "client", lambda service: fake)
    report = stack_setup.Report()
    stack_setup.check_graph("g-x", "123456789012", report)
    assert report.failures == failures


def test_unset_graph_fails():
    report = stack_setup.Report()
    stack_setup.check_graph(None, "123456789012", report)
    assert report.failures == 1
