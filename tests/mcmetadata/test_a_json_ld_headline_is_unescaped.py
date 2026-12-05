"""An entity in a JSON-LD headline is a character, not text.

examiner.net, 2026-12-05. The page's structured data reads

    "headline":"Petition to stop Independence data center sits in judge&#8217;s hands"

and the stored headline read "... sits in judge ;s hands": the entity was
passed through as text, and the title normaliser removed "&#8217" as though it
were a URL parameter, leaving the semicolon behind.
"""

from src.mcmetadata.structured_data import extract_from_html

PAGE = """<html><head>
<title>Petition to stop Independence data center sits in judge's hands - The Examiner</title>
<script type="application/ld+json">
{"@context":"https://schema.org","@graph":[{"@type":"Article",
 "headline":"Petition to stop Independence data center sits in judge&#8217;s hands",
 "author":{"name":"Jeffrey Fox"}}]}
</script></head><body><p>Story.</p></body></html>"""


def test_the_apostrophe_survives():
    title = extract_from_html(PAGE).get("title")
    assert title == "Petition to stop Independence data center sits in judge’s hands"
    assert "&#" not in title and " ;" not in title


def test_a_named_entity_is_unescaped_too():
    page = PAGE.replace("judge&#8217;s hands", "Smith &amp; Sons win")
    assert extract_from_html(page).get("title").endswith("Smith & Sons win")
