from common.tfidf import TfidfIndex


def test_identical_text_scores_highest():
    docs = [
        "Federal Reserve cuts interest rates by 50 basis points",
        "Local bakery wins award for best sourdough bread",
        "US recession fears grow as jobless claims rise",
    ]
    index = TfidfIndex(docs)
    scores = index.score("Federal Reserve interest rates")

    assert scores[0] == max(scores)
    assert scores[0] > scores[1]


def test_unrelated_query_scores_near_zero():
    docs = ["Federal Reserve interest rate decision expected Wednesday"]
    index = TfidfIndex(docs)
    scores = index.score("recipe for chocolate chip cookies")
    assert scores[0] == 0.0


def test_empty_query_does_not_raise():
    index = TfidfIndex(["some headline text here"])
    scores = index.score("")
    assert scores == [0.0]
