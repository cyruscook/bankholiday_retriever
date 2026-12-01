import importlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from urllib3.response import HTTPResponse

from src import notice_retriever


def response(status, headers=None, body=b""):
    return HTTPResponse(status=status, headers=headers, body=body)


@pytest.mark.parametrize(
    ("headers", "reason"),
    [
        ({}, "upstream returned HTTP 202 instead of XML"),
        ({"Retry-After": "bad"}, "upstream returned HTTP 202 instead of XML"),
        ({"Retry-After": "11"}, "upstream returned HTTP 202 instead of XML"),
        (
            {"x-amzn-waf-action": "challenge", "Retry-After": "3"},
            "upstream access protection",
        ),
    ],
)
def test_feed_stops_on_empty_202_without_usable_retry(monkeypatch, headers, reason):
    http, callback, sleep = Mock(), Mock(), Mock()
    http.request.return_value = response(202, headers)
    monkeypatch.setattr(notice_retriever.time, "sleep", sleep)

    with pytest.raises(
        notice_retriever.NoticeRetrievalError,
        match=f"London Gazette feed page 1: {reason}",
    ):
        notice_retriever.fetch_all_notices(http, "London", "term", callback)

    http.request.assert_called_once()
    sleep.assert_not_called()
    callback.assert_not_called()


@pytest.mark.parametrize("second_status", [200, 202])
def test_feed_honours_short_retry_after_at_most_once(monkeypatch, second_status):
    http, callback, sleep = Mock(), Mock(), Mock()
    http.request.side_effect = [
        response(202, {"Retry-After": "1"}),
        response(
            second_status,
            {"Retry-After": "1"} if second_status == 202 else None,
            b"""<feed xmlns="http://www.w3.org/2005/Atom"
                     xmlns:f="https://www.thegazette.co.uk/facets">
                   <f:page-stop>1</f:page-stop><f:total>1</f:total>
                   <entry><id>https://www.thegazette.co.uk/id/notice/123</id></entry>
                 </feed>""",
        ),
    ]
    monkeypatch.setattr(notice_retriever.time, "sleep", sleep)

    if second_status == 200:
        notice_retriever.fetch_all_notices(http, "London", "term", callback)
        callback.assert_called_once_with(
            {"id": "https://www.thegazette.co.uk/id/notice/123"}
        )
    else:
        with pytest.raises(notice_retriever.NoticeRetrievalError, match="HTTP 202"):
            notice_retriever.fetch_all_notices(http, "London", "term", callback)
        callback.assert_not_called()

    assert http.request.call_count == 2
    assert http.request.call_args_list[0].args == http.request.call_args_list[1].args
    assert http.request.call_args_list[1].kwargs["retries"] is False
    assert http.request.call_args_list[1].kwargs["redirect"] is False
    sleep.assert_called_once_with(3)


@pytest.mark.parametrize("notification_fails", [False, True])
def test_lambda_feed_failure_alerts_without_publishing(monkeypatch, notification_fails):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src"))
    app = importlib.import_module("lambda_function")
    retriever = importlib.import_module("notice_retriever")
    http, s3, sns = Mock(), Mock(), Mock()
    http.request.return_value = response(202)
    monkeypatch.setattr(app, "SNS_TOPIC", "test-topic")
    monkeypatch.setattr(app.boto3, "client", {"s3": s3, "sns": sns}.__getitem__)
    monkeypatch.setattr(app.urllib3, "PoolManager", Mock(return_value=http))
    if notification_fails:
        sns.publish.side_effect = RuntimeError("SNS unavailable")

    with pytest.raises(
        retriever.NoticeRetrievalError,
        match="London Gazette feed page 1: upstream returned HTTP 202",
    ):
        app.lambda_handler({}, SimpleNamespace(aws_request_id="test-request"))

    s3.put_object.assert_not_called()
    http.request.assert_called_once()
    sns.publish.assert_called_once()
    alert = sns.publish.call_args.kwargs
    assert alert["TopicArn"] == "test-topic"
    assert "before publication" in alert["Message"]
    assert "HTTP 202" in alert["Message"]
