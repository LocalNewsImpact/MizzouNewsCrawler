"""
Byline cleaning utility for news articles.
"""

# The byline cleaner contains a lot of dynamic/legacy code that triggers many
# mypy errors. Suppress type checking here to keep CI actionable while we
# incrementally improve typing in higher-priority modules.
# mypy: ignore-errors

import html
import json
import logging
import re
from difflib import SequenceMatcher
from typing import Any

# Import telemetry system
from .byline_telemetry import BylineCleaningTelemetry

logger = logging.getLogger(__name__)


class BylineCleaner:
    """Clean and normalize author bylines from news articles."""

    # Common titles and job descriptions to remove
    TITLES_TO_REMOVE = {
        # Basic titles
        "staff",
        "reporter",
        "editor",
        "publisher",
        "writer",
        "journalist",
        "correspondent",
        "contributor",
        "freelancer",
        "intern",
        "blogger",
        # Senior/lead roles
        "senior",
        "lead",
        "chief",
        "managing",
        "executive",
        "associate",
        "assistant",
        "deputy",
        "acting",
        "interim",
        "former",
        "co-",
        # Department/beat specific
        "news",
        "sports",
        "politics",
        "business",
        "entertainment",
        "lifestyle",
        "health",
        "science",
        "technology",
        "education",
        "crime",
        "courts",
        "government",
        "city",
        "county",
        "state",
        "national",
        "international",
        "investigative",
        "feature",
        "opinion",
        "editorial",
        "column",
        "columnist",
        # Organization roles
        "director",
        "manager",
        "coordinator",
        "specialist",
        "analyst",
        "producer",
        "photographer",
        "videographer",
        "multimedia",
        # Special correspondent/contributor patterns
        "special",
        "contributing",
        "freelance",
        "guest",
        "visiting",
        # Common suffixes/prefixes
        "the",
        "for",
        "at",
        "of",
        "and",
        "from",
        "with",
        "by",
        "staff writer",
        # A title, not a name. The WSU Murrow College's student reporters carry
        # it after their names, sometimes with a desk tag ("Kevin Teeter
        # Local/WSU Murrow Fellow", 17 articles), and once between two authors
        # ("Henry Brannan Murrow Fellow Sarah Wolf"). Left in, the cleaner keeps
        # it as part of the name -- or, after a comma, returns it as a second
        # author.
        "murrow fellow",
        "to",
        "he",
        "tot",
        "teh",  # Common typos and words in "Special to"
        # Publication words (when used as titles/suffixes)
        "tribune",
        "herald",
        "gazette",
        "times",
        "post",
        "press",
        "journal",
        "daily",
        "weekly",
        "newspaper",
        "magazine",
        "publication",
        "citizen",
        "sentinel",
        "observer",
        "chronicle",
        "register",
        "dispatch",
        "record",
        "mirror",
        "beacon",
        "voice",
        "leader",
        "independent",
        # Degrees and credentials
        "phd",
        "md",
        "jd",
        "mba",
        "ma",
        "ms",
        "bs",
        "ba",
    }

    # Wire services and syndicated content sources
    # (preserve these for later filtering)
    WIRE_SERVICES = {
        "associated press",
        "ap",
        "reuters",
        "bloomberg",
        "cnn",
        "cnn newssource",
        "fox news",
        "fox",
        "nbc",
        "abc",
        "abc news",
        "cbs",
        "npr",
        "pbs",
        "usa today",
        "wall street journal",
        "new york times",
        "the new york times",
        "washington post",
        "the washington post",
        "los angeles times",
        "chicago tribune",
        "boston globe",
        "the guardian",
        "bbc",
        "politico",
        "the hill",
        "mcclatchy",
        "gannett",
        "hearst",
        "scripps",
        "sinclair",
        "afp",
        "agence france-presse",
        "agence france presse",
        # 'Kansas Reflector' is a States Newsroom affiliate — treat via
        # States Newsroom mapping instead of as an independent wire service
        "the missouri independent",
        "missouri independent",
        "missouriindependent",
        "wave",
        "wave3",
        "wave3.com",
        "states newsroom",
        "states-newsroom",
        "statesnewsroom",
        "newsusa",
        "news usa",
    }

    # Normalization mapping for wire services to canonical names
    WIRE_SERVICE_NORMALIZATION = {
        "associated press": "The Associated Press",
        "the associated press": "The Associated Press",
        "ap": "The Associated Press",
        "cnn": "CNN NewsSource",
        "cnn newssource": "CNN NewsSource",
        "hearst": "Hearst",
        "abc": "ABC News",
        "abc news": "ABC News",
        "reuters": "Reuters",
        "bloomberg": "Bloomberg",
        "npr": "NPR",
        "pbs": "PBS",
        "states newsroom": "States Newsroom",
        "states-newsroom": "States Newsroom",
        "statesnewsroom": "States Newsroom",
        "kansas reflector": "States Newsroom",
        "kansasreflector": "States Newsroom",
        "the missouri independent": "The Missouri Independent",
        "missouri independent": "The Missouri Independent",
        "missouriindependent": "The Missouri Independent",
        "wave": "WAVE",
        "wave3": "WAVE",
        "newsusa": "NewsUSA",
        "news usa": "NewsUSA",
    }
    # Journalism-specific nouns that are never names
    JOURNALISM_NOUNS = {
        # Core journalism terms
        "news",
        "editor",
        "editors",
        "reporter",
        "reporters",
        "staff",
        "writer",
        "writers",
        "journalist",
        "journalists",
        "correspondent",
        "correspondents",
        "columnist",
        "columnists",
        "publisher",
        "publishers",
        "producer",
        "producers",
        "anchor",
        "anchors",
        # Job functions
        "investigator",
        "investigators",
        "photographer",
        "photographers",
        "videographer",
        "videographers",
        "analyst",
        "analysts",
        "critic",
        "critics",
        "reviewer",
        "reviewers",
        "contributor",
        "contributors",
        "freelancer",
        "freelancers",
        "intern",
        "interns",
        # Editorial roles
        "editorial",
        "editorials",
        "opinion",
        "opinions",
        "commentary",
        "commentaries",
        "column",
        "columns",
        "feature",
        "features",
        "blog",
        "blogs",
        "blogger",
        "bloggers",
        # Publication terms
        "publication",
        "publications",
        "newspaper",
        "newspapers",
        "magazine",
        "magazines",
        "journal",
        "journals",
        "press",
        "media",
        "newsroom",
        "newsrooms",
        "bureau",
        "bureaus",
        "desk",
        "desks",
        "beat",
        "beats",
        # Content types
        "article",
        "articles",
        "story",
        "stories",
        "report",
        "reports",
        "piece",
        "pieces",
        "coverage",
        "interview",
        "interviews",
        "profile",
        "profiles",
        "content",
        "digital",
        # Time/status indicators
        "former",
        "current",
        "retired",
        "emeritus",
        "acting",
        "interim",
        "temporary",
        # Organizational
        "team",
        "teams",
        "crew",
        "crews",
        "department",
        "departments",
        "division",
        "divisions",
        "section",
        "sections",
        "unit",
        "units",
        "group",
        "groups",
        "name",
        "names",
    }

    # Organization and department patterns (not person names)
    ORGANIZATION_PATTERNS = {
        # Educational institutions
        "university",
        "college",
        "school",
        "academy",
        "institute",
        "campus",
        # Government/Military
        "department",
        "bureau",
        "agency",
        "office",
        "division",
        "unit",
        "wing",
        "squadron",
        "battalion",
        "regiment",
        "corps",
        "command",
        "affairs",
        "administration",
        "ministry",
        "council",
        "committee",
        # Business/Organization types
        "corporation",
        "company",
        "inc",
        "llc",
        "ltd",
        "group",
        "organization",
        "association",
        "foundation",
        "center",
        "centre",
        # Media/Communications
        "media",
        "communications",
        "broadcast",
        "network",
        "channel",
        "productions",
        "studios",
        "publishing",
        "syndicate",
        # Activities/Services
        "activities",
        "services",
        "operations",
        "relations",
        "resources",
        "development",
        "research",
        "studies",
        "programs",
        "initiatives",
    }

    # Wire service partial names that should be filtered
    WIRE_SERVICE_PARTIALS = {
        "associated",
        "reuters",
        "bloomberg",
        "ap news",
        "cnn news",
        "fox news",
        "nbc news",
        "abc news",
        "cbs news",
        "npr news",
        "usa today",
        "wsj",
        "nyt",
        "wapo",
        "latimes",
        "tribune",
        "mcclatchy",
        "gannett",
        "hearst",
        "scripps",
        "sinclair",
        "wave",
        "missouri independent",
        "states newsroom",
        "statesnewsroom",
        "states-newsroom",
    }

    # Patterns for common byline formats
    BYLINE_PATTERNS = [
        # "By Author Name" patterns
        r"^by\s+(.+)$",
        r"^written\s+by\s+(.+)$",
        r"^story\s+by\s+(.+)$",
        r"^report\s+by\s+(.+)$",
        # "Special to" patterns (extract name before "Special")
        r"^(.+?)\s+special\s+to?t?\s*(the|he)?\s*(.+)$",
        r"^(.+?)\s+special\s+correspondent.*$",
        r"^(.+?)\s+special\s+contributor.*$",
        # Email patterns (remove emails) - match email with optional preceding whitespace
        r"(?:^|\s+)[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b",
        # Phone number patterns (remove phones)
        r"\b\d{3}[-.]?\d{3}[-.]?\d{4}\b",
        r"\(\d{3}\)\s*\d{3}[-.]?\d{4}",
        # Social media handles and references
        r"@\w+",
        r"twitter\.com/\w+",
        r"facebook\.com/[\w.]+",
        r"twitter:\s*@?\w+",
        r"facebook:\s*[\w./]+",
        r"instagram:\s*@?\w+",
        r"linkedin:\s*[\w./]+",
        # Copyright and source attributions
        r"©.*$",
        r"copyright.*$",
        r"all rights reserved.*$",
        r"source:.*$",
        r"photo.*:.*$",
        r"image.*:.*$",
    ]

    #: A `\uXXXX` escape whose backslash the publisher lost, e.g. ptleader.com's
    #: JSON-LD `"name": "By Mallory Krumlu00a0"` -- the page's visible byline is
    #: correct ("By Mallory Kruml&nbsp;"), the structured data is not, and
    #: structured data is what the extractor prefers. Four articles stored
    #: `Mallory Krumlu00A` on 2026-09-19 before this.
    #:
    #: DECODED, not deleted: `u0027` is an apostrophe, so "Anu0027Quan" is
    #: "An'Quan" and deleting the escape would silently rename somebody. At
    #: least one digit is required, because four hex letters can occur inside a
    #: real name and a name never carries a digit here.
    #: A single token ending in a common TLD -- what is left of a contact
    #: address once the "@" is gone. Anchored at both ends against a token
    #: with no whitespace, so it can never match inside a real name.
    _DOMAIN_TAIL = re.compile(
        r"^\S+\.(?:com|net|org|co|us|edu|gov|info|news|media)$",
        re.IGNORECASE,
    )

    _LOST_ESCAPE = re.compile(
        r"(?<=[A-Za-z])u(?=[0-9a-fA-F]{4})(?=[0-9a-fA-F]*\d)([0-9a-fA-F]{4})"
    )

    @classmethod
    def _drop_contact_tokens(cls, text: str) -> str:
        """Drop a comma-separated token that is a contact address, not a name.

        ptleader.com serves `"name": "MKRUMLPTLEADER.COM"` in its JSON-LD --
        `mkruml@ptleader.com` with the "@" eaten by the CMS and the whole
        thing upper-cased. The email rule downstream needs an "@", so the
        token survived; worse, a later step strips the `.COM` and leaves
        `MKRUMLPTLEADER`, which reads as a surname. Six articles stored that
        as an author.

        This runs FIRST, while the TLD is still there to recognise. Dropping
        the whole token is the point: removing only the suffix is what
        manufactured the fake name.

        Narrow on purpose. The token must have no internal whitespace and
        must END in a TLD, so "Jr.", "J.R." and "Mary St. Clair" are
        untouched -- a name never ends in ".com".
        """
        if not text or "." not in text:
            return text
        kept = [
            token
            for token in text.split(",")
            if not cls._DOMAIN_TAIL.match(token.strip())
        ]
        # A byline that is ONLY a contact address returns empty, which the
        # empty-input path above records as noise. Returning the original
        # instead put the bug back for that case: the `.COM` was stripped
        # downstream and `MKRUMLPTLEADER` became an author.
        return ",".join(kept)

    @classmethod
    def _decode_lost_escapes(cls, text: str) -> str:
        """Turn a backslash-less `uXXXX` back into the character it names."""
        if not text:
            return text

        def _one(match: re.Match) -> str:
            try:
                return chr(int(match.group(1), 16))
            except (ValueError, OverflowError):
                return ""

        return cls._LOST_ESCAPE.sub(_one, text)

    # Author separators (order matters - more specific first)
    AUTHOR_SEPARATORS = [
        " and ",
        " & ",
        " with ",
        ", and ",
        " + ",
    ]

    # A dash or tilde in a byline means one of two things and the tail
    # decides which. "Matthew Defranks - Nathan Mills" is two reporters;
    # "John Garlock - Ktvo" is a reporter and the station that employs
    # him. Neither was handled: both arrived in the column whole, so the
    # first counted as one author with a strange name and the second
    # carried an outlet into a name field.
    #
    # Tilde and "//" already split correctly. Dash did not, which is why
    # 24 distinct bylines held several reporters in one string and 37
    # held a name with an outlet appended.
    # Dashes only. Tilde and "//" are already split correctly by the
    # existing logic, which then drops the outlet against the publication
    # list -- taking them over here replaced a working path with one that
    # keeps "Standard Democrat" as a co-author wherever that list is not
    # loaded.
    _DASH_SPLIT = re.compile(r"\s+(?:-{1,2}|–|—)\s+")

    # Trailing punctuation left where a separator had nothing after it:
    # "Cecilia Velazquez -", "Courtney Waters --".
    _TRAILING_SEPARATOR = re.compile(r"[\s]*(?:-{1,3}|–|—|:|,)\s*$")

    # Name shape, used only to tell a co-author from an outlet. Particles
    # may lead or repeat: "de la Cruz", "Maria de los Angeles Rodriguez".
    _PARTICLE = (
        r"(?:de|del|della|der|den|des|van|von|la|las|le|les|los|du|da|das|"
        r"dos|bin|ibn|al|el|st|ter|te|di|do)"
    )
    # A quoted nickname is part of the name, not a defect: 'Meredith "Kit"
    # Bromfield', "William 'Rocky' Kistner". Without the quote characters
    # here those read as not-a-name and would be held for review, which is
    # a hold on a correct value.
    _NAME_WORD = r"[\"'\u2018\u201c]?[A-Z][\w'\u2019.-]*[\"'\u2019\u201d]?"
    _NAME_SHAPE = re.compile(
        rf"^(?:{_PARTICLE}\s+)*{_NAME_WORD}"
        rf"(?:\s+(?:{_PARTICLE}\s+)*{_NAME_WORD}){{1,5}}$",
        re.UNICODE,
    )

    @classmethod
    def _looks_like_a_person(cls, value: str) -> bool:
        """Two or more name-shaped words, allowing particles and initials."""
        return bool(cls._NAME_SHAPE.match((value or "").strip()))

    @classmethod
    def normalise_dash_separators(cls, byline: str) -> str:
        """Rewrite dash-joined bylines so the rest of the pipeline sees them.

        Returns a comma-joined string of the parts that look like people.
        A part that does not -- a station, a section, a job title -- is
        dropped, which is what the source-removal step would have done had
        the outlet arrived in a field of its own.

        Left alone when no part looks like a person, so a byline this
        cannot read reaches the existing logic unchanged rather than being
        emptied by a rule that did not understand it.
        """
        if not byline:
            return byline
        text = cls._TRAILING_SEPARATOR.sub("", byline).strip()
        parts = [p.strip() for p in cls._DASH_SPLIT.split(text) if p and p.strip()]
        if len(parts) < 2:
            return text
        people = [p for p in parts if cls._looks_like_a_person(p)]
        if not people:
            return text
        return ", ".join(people)

    # ------------------------------------------------------------------
    # FOUR WAYS A CAPTURE IS NOT THE BYLINE IT LOOKS LIKE.
    #
    # All four are pattern, not judgement, and all four were reaching the
    # corpus whole: 183 photo credits, the whole Missouri Independent family
    # (Rudi Keller alone split 266/126 across two spellings of his own name),
    # doubled names and usernames run onto surnames.
    # ------------------------------------------------------------------

    #: A photo credit, in the forms these sites actually print: `Photo`,
    #: `Photos`, `File Photo`, `All Photos`, with an optional qualifier.
    _PHOTO_CREDIT = re.compile(
        r"(?i)(?:^|\s)(?:all\s+|file\s+|staff\s+|courtesy\s+|submitted\s+)?photos?(?:\s|$)"
    )

    #: A courtesy credit: `Courtesy Port of Columbia` names who supplied
    #: something, not who reported it.
    _COURTESY = re.compile(r"(?i)^\s*courtesy\b")

    #: Segments of a byline. A credit is usually its own comma segment --
    #: "Chris Higgins, File Photo" -- and the segment is the unit dropped.
    _SEGMENTS = re.compile(r"\s*[,;]\s*|\s+/\s+")

    @classmethod
    def drop_photo_credits(cls, byline: str) -> str:
        """Remove the segments that credit a PHOTOGRAPH, not the reporting.

        A photo credit is not a weak byline to be trimmed into a good one. It
        names who supplied a picture, and salvaging the name from it credits
        somebody with writing a story they photographed: `Cameron Montemayor
        File Photo` would become a byline for a reporter with 302 real ones,
        on a story he did not write. `Jim Faasen Photos` is eleven such
        stories.

        So a segment carrying the marker is DROPPED, not trimmed. Where the
        byline and the credit are merged -- "Chris Higgins, File Photo" --
        that leaves the real byline behind. Where the credit is the whole
        string, it leaves nothing, which is the right answer: the article has
        no byline, and an empty field says so where an invented one does not.
        """
        if not byline:
            return byline
        parts = cls._SEGMENTS.split(byline)
        if not any(
            cls._PHOTO_CREDIT.search(p) or cls._COURTESY.match(p) for p in parts
        ):
            return byline
        kept = [
            part.strip()
            for part in parts
            if part
            and part.strip()
            and not cls._PHOTO_CREDIT.search(part)
            and not cls._COURTESY.match(part)
        ]
        return ", ".join(kept)

    #: A CMS account, not a person: `Administrator`, `Admin`, `ohtadmin`.
    _CMS_ACCOUNT = re.compile(
        r"(?i)^\s*(?:[a-z0-9_.-]*admin(?:istrator)?|webmaster)\s*$"
    )

    @classmethod
    def drop_cms_account(cls, byline: str) -> str:
        """A byline that is only a CMS login is no byline.

        `Administrator` stood on 28 My Lynnwood News stories and `ohtadmin` on
        5 Port Townsend Leader ones: the account the story was posted from,
        which says nothing about who wrote it.
        """
        if byline and cls._CMS_ACCOUNT.match(byline):
            return ""
        return byline

    #: Separators a masthead is hung off a name with: "Rudi Keller - MISSOURI
    #: INDEPENDENT", "... | Missouri Independent", "... ~ Missouri Independent".
    #: `ERICK BENGEL Special to the Yakima Herald-Republic` -- left as
    #: `ERICK BENGEL Special to`, the byline read as nothing.
    _MASTHEAD_JOIN = re.compile(
        r"(?i)(?:\s*[|~\u2013\u2014-]+|\s+(?:special\s+to|for)(?:\s+the)?)\s*$"
    )

    @staticmethod
    def _without_article(tokens: tuple[str, ...]) -> tuple[str, ...]:
        """`the missouri independent` and `missouri independent` are one name.

        THIS IS THE WHOLE BUG. The publication cache holds the canonical name
        from `sources`, which carries the article -- `the missouri
        independent` -- and the matcher compared n-grams for exact equality. A
        byline prints the masthead without the article, so two words were
        compared against three and 2,017 loaded publication names could never
        fire on the commonest case there is.
        """
        return tokens[1:] if tokens and tokens[0] == "the" else tokens

    def drop_trailing_publication(self, byline: str) -> str:
        """Trim the newsroom's own name off the end of its reporter's byline.

        `Rudi Keller Missouri Independent` is Rudi Keller. The corpus carries
        126 articles under that string and 266 under his name, so every count
        drawn off either is wrong by the other.
        """
        if not byline:
            return byline
        names = set()
        for name in self.get_publication_names():
            tokens = self._without_article(tuple(str(name).lower().split()))
            if len(tokens) >= 2:  # one word is far too eager to strip
                names.add(tokens)
        if not names:
            return byline
        words = byline.split()
        lowered = [w.lower().strip(".,|~") for w in words]
        for size in range(min(6, len(words) - 1), 1, -1):
            tail = self._without_article(tuple(lowered[-size:]))
            if tail in names or tuple(lowered[-size:]) in names:
                trimmed = " ".join(words[:-size])
                return self._MASTHEAD_JOIN.sub("", trimmed).strip()
        return byline

    #: A job title printed on the line under the name: `World staff writer`,
    #: `Herald staff reporter`, `Correspondent`.
    _TITLE_TAIL = re.compile(
        r"(?i)\b(?:staff\s+(?:writer|reporter|photographer)s?|correspondents?|"
        # Bare `writer` only as the pages print it, lowercase: `Anna Writer`
        # and `Anna Fellow` are surnames. A fellowship needs its qualifier.
        r"contributing\s+writers?|(?-i:writers?)|"
        r"(?:(?:wsu|murrow|news)\s+)+fellows?)\s*$"
    )

    #: Where the publisher broke the line. TownNews writes the author field as
    #: `Name<br>World staff writer`; its meta tag keeps the `<br>` as a double
    #: space -- or as nothing at all, which leaves `DìazWorld staff writer`.
    _LINE_BREAK = re.compile(r"(?i)\s*<br\s*/?>\s*|\s*\n\s*|\s{2,}")

    #: A comma, semicolon or spaced dash before the title: `Theresa Brandt,
    #: UD Staff Writer`, `LISA MASCARO - AP Congressional Correspondent`.
    _SEGMENT_BEFORE_TITLE = re.compile(r"\s*[,;]\s*|\s+[-\u2013\u2014]+\s+")

    #: A line that continues the names rather than starting the title.
    _NAME_CONTINUES = re.compile(r"(?i)^(?:and|&)\s|^,")

    def drop_title_line(self, byline: str) -> str:
        """Drop the newsroom-and-title line printed under a reporter's name.

        `Reneé Dìaz <br> World staff writer` is Reneé Dìaz. The title words
        were already removed downstream, but `World` -- the masthead's short
        name -- is name-shaped, so 115 of 171 Wenatchee World bylines were
        stored as `Reneé Dìaz World`, `Reneé Dìaz Word` (the page's own typo)
        or `Renee DiazWorld`, and 30 more, glued, were emptied.

        Cut only at the publisher's own boundary:

        - a line break, or the double space it leaves -- unless the line goes
          on with the names (`Sandra Tan  and Deidre Williams News Staff
          Reporters`);
        - this source's own name words, even glued onto the surname
          (`Kalie Worthen World`, `DìazWorld`);
        - a capital glued onto three or more lowercase letters (`DìazEmpire
          Press`) -- never `McDonald`, `LaToya`.

        Without a boundary the title phrase alone goes and every name word
        stays: left to the title rule, a two-word name beside it is half title
        words and the whole byline was emptied (`John Smith staff writer`).

        A title in its own comma or dash segment (`Theresa Brandt, UD Staff
        Writer`) is left to the rules downstream, which drop the segment; cut
        here, the outlet before the title became a co-author.
        """
        if not byline:
            return byline
        text = html.unescape(byline)
        lines = [p.strip() for p in self._LINE_BREAK.split(text) if p and p.strip()]
        if not any(
            self._TITLE_TAIL.search(part)
            for line in lines
            for part in self._AND_SPLIT.split(line)
        ):
            return text
        kept: list[str] = []
        for line in lines:
            if not kept:
                kept.append(line)
                continue
            if self._NAME_CONTINUES.match(line):
                kept[-1] = f"{kept[-1]} {line}"
            elif not self._looks_like_a_person(
                self._name_in_part(kept[-1]).split(",")[-1].strip()
            ):
                # `Larissa  Babiak`: a double space inside a name, not a break.
                kept[-1] = f"{kept[-1]} {line}"
            elif self._TITLE_TAIL.search(line) and not self._looks_like_a_person(
                self._TITLE_TAIL.sub("", line).strip(" ,;")
            ):
                continue  # `World staff writer`: the line under the name
            else:
                kept.append(line)
        return ", ".join(
            "".join(self._name_in_part(part) for part in self._AND_SPLIT.split(line))
            for line in kept
        ).strip()

    #: Co-authors joined in prose: `Reneé Dìaz World staff writer and Johanna
    #: Bejarano ...`. The joiner is kept (a capturing split) so it survives.
    _AND_SPLIT = re.compile(r"(\s+(?:and|&)\s+)", re.IGNORECASE)

    def _name_in_part(self, text: str) -> str:
        """One co-author's part with a trailing title, and its newsroom, cut."""
        match = self._TITLE_TAIL.search(text)
        if match is None or self._AND_SPLIT.fullmatch(text):
            return text
        head = text[: match.start()]
        separators = list(self._SEGMENT_BEFORE_TITLE.finditer(head))
        if separators:
            last = separators[-1]
            segment = head[last.end() :].strip()
            if not segment or self._is_own_masthead(segment):
                # `Taylor James; Staff Writer`, `Reneé Dìaz, World staff writer`
                return head[: last.start()].strip()
            cut = self._without_masthead(segment)
            if cut == segment:
                return text  # an outlet's segment: the rules downstream drop it
            return f"{head[: last.end()]}{cut}"
        head = head.strip()
        if not head:
            return text  # a title alone: the title rule's to judge
        return self._without_masthead(head) or head

    def _own_words(self) -> set[str]:
        source = (self._current_source_name or "").lower()
        return {w for w in re.findall(r"[^\W\d_]+", source) if len(w) > 2} - {"the"}

    def _is_own_masthead(self, text: str) -> bool:
        """`World` on Wenatchee World: words of this source's name and no others."""
        words = re.findall(r"[^\W\d_]+", text.lower())
        return bool(words) and set(words) <= self._own_words()

    #: Words that make the far side of a slash an outlet or a title, not a
    #: second reporter: `Aspen Ford/Washington State Standard`, `Elena
    #: Perry/The Spokesman-Review`, `Kevin Teeter NonStop Local/WSU Murrow
    #: News Fellow`.
    _OUTLET_WORDS = frozenset(
        """standard review spokesman-review sun observer herald herald-republic
        republic news press times post journal tribune gazette radio
        broadcasting public media network leader record chronicle daily weekly
        fellow fellows local wsu murrow columbian report magazine online tv
        staff writer reporter correspondent contributor photographer editor
        kuow kxly kirotv kiro king5 komo""".split()
    )

    #: `Name/Outlet` -- one slash, not a URL, not `//`.
    _SLASH = re.compile(r"(?<![/:])\s*/\s*(?!/)")

    def drop_slash_outlet(self, byline: str) -> str:
        """`Aspen Ford/Washington State Standard` is Aspen Ford.

        The slash is the publisher's own boundary between a reporter and the
        outlet, or title, the story came from. Stored as written: 16 Chinook
        Observer stories as `Aspen Ford/Washington`, 20 KHQ ones as `Kevin
        Teeter Local/WSU Murrow Fellow`, 7 Spokane Public Radio co-bylines as
        `Elena Perry/ Spokesman-Review`. The far side is dropped when it is an
        outlet or a title; when it is a second person (`Jane Doe/John Roe`)
        both are kept. The near side loses this source's own masthead words:
        `Kevin Teeter NonStop Local` on KHQ NonStop Local is Kevin Teeter.
        """
        if not byline or "/" not in byline or "://" in byline:
            return byline
        out = []
        for segment in re.split(r"\s*[,;]\s*", byline):
            parts = self._SLASH.split(segment, maxsplit=1)
            if len(parts) != 2:
                out.append(segment)
                continue
            near, far = parts[0].strip(), parts[1].strip()
            if not self._looks_like_a_person(self._without_masthead(near) or near):
                out.append(segment)
                continue
            if self._is_outlet(far):
                out.append(self._without_masthead(near) or near)
            elif self._looks_like_a_person(far):
                out.extend([near, far])
            else:
                out.append(segment)
        return ", ".join(p for p in out if p)

    def _is_outlet(self, text: str) -> bool:
        lowered = text.lower().strip()
        words = re.findall(r"[\w-]+", lowered)
        if not words:
            return False
        if words[0] == "the":
            words = words[1:]
        name = " ".join(words)
        return (
            bool(set(words) & self._OUTLET_WORDS)
            or name in self.get_publication_names()
            or self._is_own_masthead(text)
            or not self._looks_like_a_person(text)
        )

    #: A capital glued onto the end of a name: `DìazWorld`, `MeatsWorld`.
    _GLUED_CAPITAL = re.compile(r"(?<=[^\W\d_])(?=[A-Z])")

    def _without_masthead(self, head: str) -> str:
        """``head`` (the words before a title) with the newsroom's words cut.

        Cut are this source's own name words at the end -- spaced or glued --
        and anything after a capital glued onto three or more lowercase
        letters. Returned unchanged when neither is there.
        """
        own = self._own_words()
        cut = head.strip()
        while True:
            for word in own:
                tail = cut[-len(word) :]
                before = cut[: -len(word)]
                if tail.lower() != word or not tail[:1].isupper() or not before:
                    continue
                if before[-1].isspace() or before[-1].islower():
                    cut = before.rstrip()
                    break
            else:
                break
        for glue in reversed(list(self._GLUED_CAPITAL.finditer(cut))):
            token_start = cut.rfind(" ", 0, glue.start()) + 1
            lowered = cut[token_start : glue.start()]
            if len(lowered) >= 4 and sum(c.islower() for c in lowered[-3:]) == 3:
                cut = cut[: glue.start()].rstrip()
                break
        return cut

    @classmethod
    def drop_repeated_name(cls, byline: str) -> str:
        """`Jon Dykstra Jon Dykstra` is Jon Dykstra, on 52 articles."""
        if not byline:
            return byline
        words = byline.split()
        if len(words) % 2:
            return byline
        half = len(words) // 2
        first, second = words[:half], words[half:]
        if [w.lower() for w in first] == [w.lower() for w in second]:
            return " ".join(first)
        return byline

    @classmethod
    def drop_own_username(cls, byline: str) -> str:
        """Drop a trailing token that is the reporter's own name squashed.

        `John Hacker Jhacker` and `Bill Battle Battleb` are a CMS username run
        onto the display name -- first initial plus surname, or surname plus
        first initial. 85 and 63 articles respectively, each splitting a real
        reporter's byline in two.

        Only those two shapes, and only against the name it follows, so an
        actual third name is never mistaken for one.
        """
        if not byline:
            return byline
        words = byline.split()
        if len(words) < 3:
            return byline
        tail = words[-1].lower()
        if not tail.isalpha():
            return byline
        given, surname = words[0].lower(), words[-2].lower()
        if not given or not surname:
            return byline
        if tail in (given[:1] + surname, surname + given[:1]):
            return " ".join(words[:-1])
        return byline

    def __init__(self, enable_telemetry: bool = True, dataset_id: str | None = None):
        """Initialize the byline cleaner.

        `dataset_id` is stamped on the telemetry this cleaner writes, so a
        byline question can be asked per dataset without joining back
        through the article to its candidate link.
        """
        # Compile regex patterns for efficiency
        self.compiled_patterns = [
            re.compile(pattern, re.IGNORECASE) for pattern in self.BYLINE_PATTERNS
        ]

        # Create title removal pattern
        titles_pattern = (
            r"\b(?:"
            + "|".join(re.escape(title) for title in self.TITLES_TO_REMOVE)
            + r")\b"
        )
        self.title_pattern = re.compile(titles_pattern, re.IGNORECASE)

        # Initialize telemetry
        self.telemetry = BylineCleaningTelemetry(
            enable_telemetry=enable_telemetry, dataset_id=dataset_id
        )

        # Dynamic publication filter cache
        self._publication_cache: set[Any] | None = None
        self._publication_cache_timestamp: float | None = None
        # Broadcasters named by call letters (`KBIA`), loaded with the names
        # above: see `_is_call_letters`.
        self._call_letters_cache: set[str] = set()

        # Organization filter cache
        self._organization_cache: set[Any] | None = None
        self._organization_cache_timestamp: float | None = None

        # Wire service detection tracking
        self._detected_wire_services: list[Any] = []

        # Current source name for wire service filtering
        self._current_source_name: str | None = None

    def clean_byline(
        self,
        byline: str,
        return_json: bool = False,
        source_name: str | None = None,
        article_id: str | None = None,
        candidate_link_id: str | None = None,
        source_id: str | None = None,
        source_canonical_name: str | None = None,
    ) -> list[str] | dict:
        """
        Clean a raw byline string with comprehensive telemetry.

        Args:
            byline: Raw byline text from article
            return_json: If True, return detailed JSON with metadata
            source_name: Optional source/publication name to remove
            article_id: Article ID for telemetry
            candidate_link_id: Candidate link ID for telemetry
            source_id: Source ID for telemetry
            source_canonical_name: Canonical source name for telemetry

        Returns:
            List of cleaned author names or JSON object with details.
            When return_json=True, includes wire_service_detected flag for
            downstream article classification.
        """
        # Start telemetry session
        self.telemetry.start_cleaning_session(
            raw_byline=byline,
            article_id=article_id,
            candidate_link_id=candidate_link_id,
            source_id=source_id,
            source_name=source_name,
            source_canonical_name=source_canonical_name,
        )

        try:
            # Reset wire service detection for this cleaning session
            self._detected_wire_services = []

            # Store source name for wire service filtering
            self._current_source_name = source_canonical_name or source_name

            # Dash-joined bylines, before anything else reads them.
            byline = self._decode_lost_escapes(byline)
            byline = self._drop_contact_tokens(byline)

            # THE ORDER HERE IS THE RULE.
            #
            # Photo credits go first, because every rule after this one tries
            # to salvage a name and a credit is the one case where salvaging
            # is the error: `Cameron Montemayor File Photo` trimmed to a
            # byline credits a reporter with a story he photographed.
            byline = self.drop_cms_account(byline)
            byline = self.drop_photo_credits(byline)
            # A `Name/Outlet` slash, before the title step reads the tail.
            byline = self.drop_slash_outlet(byline)
            # The title line under the name, while the publisher's own line
            # break still says where the name ends.
            byline = self.drop_title_line(byline)
            # Then the masthead, BEFORE the dash split. `Rudi Keller -
            # MISSOURI INDEPENDENT` reaching `normalise_dash_separators`
            # first becomes two authors, because an uppercase masthead is
            # name-shaped; trimmed first, it is one reporter.
            byline = self.drop_trailing_publication(byline)
            byline = self.normalise_dash_separators(byline)
            byline = self.drop_repeated_name(byline)
            byline = self.drop_own_username(byline)

            if not byline or not byline.strip():
                self.telemetry.finalize_cleaning_session(
                    final_authors=[],
                    cleaning_method="empty_input",
                    likely_valid_authors=False,
                    likely_noise=True,
                )
                return self._format_result([], return_json)

            # Step 1: Wire service detection (BEFORE source removal to avoid
            # corruption)
            detected_wire_service = None
            if self._is_wire_service(byline):
                # Get the detected wire service name
                detected_wire_service = (
                    self._detected_wire_services[-1]
                    if self._detected_wire_services
                    else None
                )

                # Check if this wire service is from the publication's
                # own source
                if (
                    detected_wire_service
                    and self._current_source_name
                    and self._is_wire_service_from_own_source(
                        detected_wire_service, self._current_source_name
                    )
                ):
                    # This is local content - continue with normal processing
                    # to extract author name
                    self.telemetry.log_transformation_step(
                        step_name="wire_service_detection",
                        input_text=byline,
                        output_text=byline,
                        transformation_type="classification",
                        confidence_delta=0.6,
                        notes=(
                            f"Detected own-source wire service "
                            f"'{detected_wire_service}' - extracting "
                            f"author name"
                        ),
                    )

                    # Clear the wire service detection since this is local
                    # content
                    self._detected_wire_services = []

                else:
                    # This is syndicated content
                    # Check if there's an author name before the wire service
                    # (e.g., "Trisha Easto USA TODAY")
                    author_extracted = None
                    if detected_wire_service:
                        author_extracted = self._extract_author_from_wire_byline(
                            byline, detected_wire_service
                        )

                    if author_extracted:
                        # We found an author name - extract it
                        self.telemetry.log_transformation_step(
                            step_name="wire_service_detection",
                            input_text=byline,
                            output_text=author_extracted,
                            transformation_type="syndicated_author_extraction",
                            confidence_delta=0.8,
                            notes=(
                                f"Detected syndicated wire service "
                                f"'{detected_wire_service}' - extracted "
                                f"author '{author_extracted}'"
                            ),
                        )

                        self.telemetry.finalize_cleaning_session(
                            final_authors=[author_extracted],
                            cleaning_method="wire_service_author_extraction",
                            likely_valid_authors=True,
                            likely_noise=False,
                        )
                        return self._format_result([author_extracted], return_json)
                    else:
                        # No author name found - preserve wire service as-is
                        self.telemetry.log_transformation_step(
                            step_name="wire_service_detection",
                            input_text=byline,
                            output_text=byline,
                            transformation_type="classification",
                            confidence_delta=0.8,
                            notes=(
                                f"Detected syndicated wire service "
                                f"'{detected_wire_service}' - preserving as-is"
                            ),
                        )

                        self.telemetry.finalize_cleaning_session(
                            final_authors=[byline.strip()],
                            cleaning_method="wire_service_passthrough",
                            likely_valid_authors=True,
                            likely_noise=False,
                        )
                        return self._format_result([byline.strip()], return_json)

            # Step 2: Check for "Special to" patterns BEFORE source
            # removal (because source removal might break the pattern
            # matching)
            special_extracted = self._extract_special_contributor(byline)
            if special_extracted:
                logger.debug(
                    f"Extracted using special contributor pattern: {special_extracted}"
                )

                # Clean the extracted name and skip most processing
                cleaned_name = self._clean_author_name(special_extracted)
                if cleaned_name:
                    final_authors = [cleaned_name]

                    self.telemetry.log_transformation_step(
                        step_name="special_contributor_extraction",
                        input_text=byline,
                        output_text=special_extracted,
                        transformation_type="special_pattern_extraction",
                        confidence_delta=0.8,
                        notes="Extracted special contributor and skipped standard processing",
                    )

                    self.telemetry.finalize_cleaning_session(
                        final_authors=final_authors,
                        cleaning_method="special_contributor",
                        likely_valid_authors=True,
                        likely_noise=False,
                    )
                    return self._format_result(final_authors, return_json)

            # Step 3: Source name removal (for standard processing)
            cleaned_byline = byline
            if source_name:
                original_byline = byline
                cleaned_byline = self._remove_source_name(byline, source_name)

                self.telemetry.log_transformation_step(
                    step_name="source_removal",
                    input_text=original_byline,
                    output_text=cleaned_byline,
                    transformation_type="source_filtering",
                    removed_content=(
                        original_byline if cleaned_byline != original_byline else None
                    ),
                    confidence_delta=0.1 if cleaned_byline != original_byline else 0.0,
                    notes=f"Removed source name: {source_name}",
                )

                if cleaned_byline != byline:
                    logger.debug(f"Source removed: '{byline}' -> '{cleaned_byline}'")

            # Step 3.5: Dynamic publication name filtering
            if self._is_publication_name(cleaned_byline):
                self.telemetry.log_transformation_step(
                    step_name="dynamic_publication_filter",
                    input_text=cleaned_byline,
                    output_text="",
                    transformation_type="publication_filtering",
                    removed_content=cleaned_byline,
                    confidence_delta=0.9,
                    notes="Removed publication name using dynamic filter",
                )

                self.telemetry.finalize_cleaning_session(
                    final_authors=[],
                    cleaning_method="publication_filtered",
                    likely_valid_authors=False,
                    likely_noise=True,
                )
                return self._format_result([], return_json)

            logger.debug(f"Processing byline: {cleaned_byline}")

            # Step 4: Standard pattern extraction
            text = cleaned_byline.lower().strip()
            extracted_text = None
            pattern_used = None

            for i, pattern in enumerate(self.compiled_patterns[:4]):
                match = pattern.search(text)
                if match:
                    if match.groups():
                        extracted_text = match.group(1).strip()
                    else:
                        extracted_text = match.group(0).strip()
                    pattern_used = f"pattern_{i}"
                    logger.debug(f"Extracted using pattern: {extracted_text}")
                    break

            if not extracted_text:
                extracted_text = cleaned_byline.strip()
                pattern_used = "no_pattern"
                logger.debug("No pattern matched, using full text")

            self.telemetry.log_transformation_step(
                step_name="pattern_extraction",
                input_text=cleaned_byline,
                output_text=extracted_text,
                transformation_type="text_extraction",
                confidence_delta=(0.2 if pattern_used != "no_pattern" else 0.0),
                notes=f"Used {pattern_used}",
            )

            # Step 4: Remove unwanted patterns (emails, phones, etc.)
            before_pattern_removal = extracted_text
            cleaned_text = self._remove_patterns(extracted_text)

            if cleaned_text != before_pattern_removal:
                self.telemetry.log_transformation_step(
                    step_name="pattern_removal",
                    input_text=before_pattern_removal,
                    output_text=cleaned_text,
                    transformation_type="noise_removal",
                    removed_content=(
                        f"Removed: "
                        f"{before_pattern_removal.replace(cleaned_text, '').strip()}"
                    ),
                    confidence_delta=0.1,
                    notes="Removed emails, phones, and other patterns",
                )

            logger.debug(f"After removing patterns: {cleaned_text}")

            # Step 5: Extract individual authors
            before_author_extraction = cleaned_text

            # If we used special contributor extraction, we already have
            # a single clean author name, so bypass _extract_authors
            if special_extracted:
                authors = [cleaned_text]
                self.telemetry.log_transformation_step(
                    step_name="author_extraction",
                    input_text=before_author_extraction,
                    output_text=str(authors),
                    transformation_type="special_contributor_bypass",
                    confidence_delta=0.3,
                    notes="Bypassed _extract_authors for special contributor",
                )
            else:
                authors = self._extract_authors(cleaned_text)
                self.telemetry.log_transformation_step(
                    step_name="author_extraction",
                    input_text=before_author_extraction,
                    output_text=str(authors),
                    transformation_type="name_parsing",
                    confidence_delta=0.2,
                    notes=f"Extracted {len(authors)} potential authors",
                )

            logger.debug(f"Extracted authors: {authors}")

            # Check if smart processing was used
            if (
                isinstance(authors, list)
                and len(authors) >= 1
                and authors[0] == "__SMART_PROCESSED__"
            ):
                smart_names = authors[1:]
                cleaned_names = []

                for name in smart_names:
                    cleaned_name = self._clean_author_name(name)
                    if cleaned_name.strip():
                        cleaned_names.append(cleaned_name.strip())

                self.telemetry.log_transformation_step(
                    step_name="smart_processing",
                    input_text=str(smart_names),
                    output_text=str(cleaned_names),
                    transformation_type="smart_name_cleaning",
                    confidence_delta=0.3,
                    notes="Used smart processing for name cleaning",
                )

                final_authors = self._deduplicate_authors(cleaned_names)

                self.telemetry.finalize_cleaning_session(
                    final_authors=final_authors,
                    cleaning_method="smart_processing",
                    likely_valid_authors=len(final_authors) > 0,
                    likely_noise=len(final_authors) == 0,
                )

                return self._format_result(final_authors, return_json)

            # Step 6: Clean each author name individually
            before_name_cleaning = authors
            cleaned_authors = [self._clean_author_name(author) for author in authors]
            cleaned_authors = [author for author in cleaned_authors if author.strip()]

            self.telemetry.log_transformation_step(
                step_name="name_cleaning",
                input_text=str(before_name_cleaning),
                output_text=str(cleaned_authors),
                transformation_type="individual_name_cleaning",
                confidence_delta=0.1,
                notes=(
                    f"Cleaned {len(before_name_cleaning)} names to "
                    f"{len(cleaned_authors)}"
                ),
            )

            # Step 7: Remove duplicates and validate
            before_dedup = cleaned_authors
            final_authors = self._deduplicate_authors(cleaned_authors)

            if len(final_authors) != len(before_dedup):
                removed_duplicates = len(before_dedup) - len(final_authors)
                self.telemetry.log_transformation_step(
                    step_name="duplicate_removal",
                    input_text=str(before_dedup),
                    output_text=str(final_authors),
                    transformation_type="deduplication",
                    removed_content=f"Removed {removed_duplicates} duplicates",
                    confidence_delta=0.1,
                    notes=f"Removed {removed_duplicates} duplicate authors",
                )

            # Step 8: Final validation
            valid_authors = self._validate_authors(final_authors)

            if len(valid_authors) != len(final_authors):
                invalid_count = len(final_authors) - len(valid_authors)
                self.telemetry.log_transformation_step(
                    step_name="validation",
                    input_text=str(final_authors),
                    output_text=str(valid_authors),
                    transformation_type="validation",
                    removed_content=f"Removed {invalid_count} invalid names",
                    confidence_delta=0.1,
                    notes=f"Filtered out {invalid_count} invalid author names",
                )

            logger.debug(f"Final authors: {valid_authors}")

            # Finalize telemetry
            self.telemetry.finalize_cleaning_session(
                final_authors=valid_authors,
                cleaning_method="standard_pipeline",
                likely_valid_authors=(
                    len(valid_authors) > 0
                    and all(len(name.split()) >= 2 for name in valid_authors)
                ),
                likely_noise=len(valid_authors) == 0,
                requires_manual_review=(
                    len(valid_authors) == 0 and len(byline.strip()) > 10
                ),
            )

            return self._format_result(valid_authors, return_json)

        except Exception as e:
            # Log error and continue without telemetry
            self.telemetry.log_error(f"Cleaning error: {str(e)}", "processing")
            self.telemetry.finalize_cleaning_session(
                final_authors=[],
                cleaning_method="error_fallback",
                likely_valid_authors=False,
                requires_manual_review=True,
            )
            logger.error(f"Error cleaning byline '{byline}': {e}")
            return self._format_result([], return_json)

    def _process_single_name(self, name_text: str, return_json: bool) -> str | dict:
        """Process a single name that's already been identified as a clean name."""
        # Clean the individual name
        cleaned_name = self._clean_author_name(name_text)

        if cleaned_name.strip():
            return self._format_result([cleaned_name], return_json)
        else:
            return self._format_result([], return_json)

    def _extract_special_contributor(self, byline: str) -> str | None:
        """
        Extract author name from 'Special to' constructions.

        Handles patterns like:
        - "By JOHN DOE Special to the Herald"
        - "By JANE SMITH Special tot he Times" (with typos)
        - "By AUTHOR Special correspondent"

        Args:
            byline: The byline text to process

        Returns:
            Extracted author name or None if no pattern matches
        """
        import re

        # Normalize the byline
        text = byline.lower().strip()

        # Remove "by" prefix first
        text = re.sub(r"^by\s+", "", text)

        # Patterns to match "Special to" constructions
        special_patterns = [
            # "Name Special to [the] Publication"
            r"^(.+?)\s+special\s+(?:to|tot|teh)\s*(?:the|he)?\s*(.+)$",
            # "Name Special correspondent/contributor"
            r"^(.+?)\s+special\s+(?:correspondent|contributor).*$",
            # "Name Special" (standalone)
            r"^(.+?)\s+special\s*$",
        ]

        for pattern in special_patterns:
            match = re.match(pattern, text)
            if match:
                name_part = match.group(1).strip()
                # Make sure we have a reasonable name (at least 2 words)
                if len(name_part.split()) >= 2:
                    return name_part

        return None

    def _normalize_wire_service(self, service_name: str) -> str:
        """
        Normalize wire service name to canonical form.

        Args:
            service_name: Raw wire service name detected

        Returns:
            Normalized canonical wire service name
        """
        service_lower = service_name.lower().strip()
        return self.WIRE_SERVICE_NORMALIZATION.get(service_lower, service_name)

    def _extract_author_from_wire_byline(
        self, byline: str, wire_service: str
    ) -> str | None:
        """
        Extract author name from syndicated byline like "Trisha Easto USA TODAY".

        Args:
            byline: Full byline text
            wire_service: Detected wire service name

        Returns:
            Extracted author name, or None if not found
        """
        # Remove the wire service from the end of the byline
        byline_lower = byline.lower().strip()
        wire_lower = wire_service.lower().strip()

        # Try to find and remove the wire service from the end
        if byline_lower.endswith(wire_lower):
            author_part = byline[: -len(wire_service)].strip()
            # Also check for common patterns like "usa today" in original case
            if author_part:
                # Clean up the author part
                author_part = re.sub(r"\s+", " ", author_part)
                # Remove trailing punctuation
                author_part = re.sub(r"[,;:\-–—]+$", "", author_part).strip()

                # Verify it looks like a person name (basic check)
                # Should have at least 2 words and start with capital letter
                words = author_part.split()
                if len(words) >= 2 and author_part[0].isupper():
                    return author_part

        return None

    def _is_wire_service(self, byline: str) -> bool:
        """Check if byline is from wire service/syndicated source."""
        byline_lower = byline.lower().strip()

        # Remove common prefixes to get to the core identifier
        for prefix in ["by ", "from ", "source: ", "- "]:
            if byline_lower.startswith(prefix):
                byline_lower = byline_lower[len(prefix) :].strip()

        # A NETWORK AND A CHANNEL NUMBER IS A STATION. "ABC 17" is KMIZ in
        # Columbia, not ABC News, and "abc" in WIRE_SERVICES read every
        # "ABC 17 News Team" credit on abc17news.com as network copy: 31 of
        # the station's own stories -- city council, a barn fire, road
        # conditions -- filed as wire from 2022 on. On the station's own
        # site it is the station's own copy. On anybody else's it is still
        # copy from elsewhere, and the rules below go on deciding that.
        if self._is_own_station(byline_lower):
            return False

        # Check if the byline matches known wire services
        for wire_service in self.WIRE_SERVICES:
            if byline_lower == wire_service or byline_lower.startswith(
                wire_service + " "
            ):
                # Track detected wire service with normalization
                normalized_service = self._normalize_wire_service(wire_service)
                self._detected_wire_services.append(normalized_service)
                return True

        # Check for common wire service patterns
        wire_patterns = [
            (
                r"^(ap|reuters|bloomberg|cnn|npr|pbs)$",
                "AP/Reuters/Bloomberg/CNN/NPR/PBS",
            ),
            (
                r"^(the\s+)?(associated\s+press|new\s+york\s+times|"
                r"washington\s+post)$",
                "Major Publication",
            ),
            (
                r"^(usa\s+today|wall\s+street\s+journal|" r"los\s+angeles\s+times)$",
                "National Publication",
            ),
        ]

        for pattern, service_category in wire_patterns:
            if re.match(pattern, byline_lower):
                # Extract the actual matched service
                match = re.match(pattern, byline_lower)
                if match:
                    matched_service = match.group(0)
                    normalized_service = self._normalize_wire_service(matched_service)
                    self._detected_wire_services.append(normalized_service)
                else:
                    self._detected_wire_services.append(service_category)
                return True

        # Check for syndicated byline patterns: "Person Name USA TODAY" etc.
        # These indicate the story is syndicated when the publication is NOT
        # that service
        syndicated_suffix_patterns = [
            (r"\busa\s+today\s*$", "USA TODAY"),
            (r"\bwall\s+street\s+journal\s*$", "Wall Street Journal"),
            (r"\b(the\s+)?new\s+york\s+times\s*$", "The New York Times"),
            (r"\b(the\s+)?washington\s+post\s*$", "The Washington Post"),
            (r"\blos\s+angeles\s+times\s*$", "Los Angeles Times"),
            (r"\bassociated\s+press\s*$", "The Associated Press"),
            (r"\breuters\s*$", "Reuters"),
            (r"\bbloomberg\s*$", "Bloomberg"),
            (r"\bcnn\s*$", "CNN NewsSource"),
            (r"\bnpr\s*$", "NPR"),
            (r"\bstates\s+newsroom\s*$", "States Newsroom"),
            (r"\bkansas\s+reflector\s*$", "States Newsroom"),
            (r"\bkansasreflector\s*$", "States Newsroom"),
            (r"\b(the\s+)?missouri\s+independent\s*$", "The Missouri Independent"),
            (r"\bmissouriindependent\s*$", "The Missouri Independent"),
            (r"\bwave\s*$", "WAVE"),
            (r"\bwave3\s*$", "WAVE"),
        ]

        for pattern, service_name in syndicated_suffix_patterns:
            if re.search(pattern, byline_lower):
                # Track the detected wire service
                normalized_service = self._normalize_wire_service(service_name)
                self._detected_wire_services.append(normalized_service)
                return True

        return False

    def _basic_cleaning(self, byline: str) -> str:
        """Perform basic text cleaning and normalization."""
        # Remove extra whitespace and normalize
        cleaned = re.sub(r"\s+", " ", byline.strip())

        # Remove common prefixes
        for pattern in ["by ", "written by ", "story by ", "report by "]:
            if cleaned.lower().startswith(pattern):
                cleaned = cleaned[len(pattern) :].strip()
                break

        # Remove trailing punctuation and common suffixes
        cleaned = re.sub(r"[.,;:]+$", "", cleaned)
        cleaned = re.sub(
            r"\s+(staff|reporter|editor)$", "", cleaned, flags=re.IGNORECASE
        )

        return cleaned

    #: A broadcast network's name followed by a channel number: "ABC 17",
    #: "FOX 2", "KOMU 8". What comes after the number is the credit.
    STATION_CREDIT = re.compile(r"^(abc|nbc|cbs|fox|cw|komu|kmbc|kctv)\s*(\d{1,2})\b")

    def _is_own_station(self, byline_lower: str) -> bool:
        """Whether a credit names the station the story is published by.

        Compared with spacing and punctuation dropped, because the station
        writes itself as "ABC 17" in a byline, "ABC 17 KMIZ News" in our
        sources table and "abc17news.com" in its domain.
        """
        match = self.STATION_CREDIT.match(byline_lower)
        source = getattr(self, "_current_source_name", None)
        if not match or not source:
            return False
        station = match.group(1) + match.group(2)
        return station in re.sub(r"[^a-z0-9]", "", source.lower())

    def _is_wire_service_from_own_source(
        self, wire_service: str, source_name: str
    ) -> bool:
        """
        Check if detected wire service is from the publication's own source.

        Returns True if the wire service matches the source (local content),
        False if it's syndicated content.
        """
        if not wire_service or not source_name:
            return False

        # Calculate similarity using same logic as backfill script
        from difflib import SequenceMatcher

        # Normalize for comparison
        def normalize_for_comparison(text: str) -> str:
            import re

            text = text.lower().strip()
            # Remove articles and common publication words
            text = re.sub(
                r"\b(the|a|an|news|press|daily|weekly|times|post|gazette|herald|tribune|journal)\b",
                "",
                text,
            )
            # Remove extra whitespace and punctuation
            text = re.sub(r"[^\w\s]", "", text)
            text = re.sub(r"\s+", " ", text).strip()
            return text

        norm_wire = normalize_for_comparison(wire_service)
        norm_source = normalize_for_comparison(source_name)

        # Calculate similarity
        similarity = SequenceMatcher(None, norm_wire, norm_source).ratio()

        # High similarity threshold - this is the publication's own content
        if similarity > 0.7:  # 70% similarity threshold
            return True

        # Check for direct substring matches (case insensitive)
        wire_lower = wire_service.lower()
        source_lower = source_name.lower()

        # Check if wire service is contained in source name or vice versa
        if wire_lower in source_lower or source_lower in wire_lower:
            return True

        return False

    def _remove_source_name(self, text: str, source_name: str) -> str:
        """Remove source/publication name from author text using
        fuzzy matching."""
        if not source_name or not text:
            return text

        # Normalize both strings for comparison
        def normalize_for_comparison(input_text: str) -> str:
            """Normalize text for fuzzy comparison.

            Note: Preserves hyphens in publication names like 'News-Leader'.
            """
            # Convert to lowercase
            normalized = input_text.lower()
            # Remove most punctuation, but keep hyphens
            normalized = re.sub(r"[^\w\s-]", " ", normalized)
            # Normalize spaces
            normalized = re.sub(r"\s+", " ", normalized).strip()
            return normalized

        normalized_source = normalize_for_comparison(source_name)
        normalized_text = normalize_for_comparison(text)

        # Skip if source name is too short (likely false positive)
        if len(normalized_source) < 3:
            return text

        # Calculate similarity ratio for exact match detection
        similarity = SequenceMatcher(None, normalized_source, normalized_text).ratio()

        # High similarity threshold - likely just the publication name
        if similarity > 0.8:
            logger.info(
                f"Removing publication name (similarity: "
                f"{similarity:.2f}): '{text}' matches '{source_name}'"
            )
            return ""

        # Check if source name is contained within the text (partial match)
        # BUT only if the text is mostly just the source name (not author +
        # source)
        if normalized_source in normalized_text:
            # Calculate how much of the text is NOT the source name
            remaining_text = normalized_text.replace(normalized_source, "").strip()
            if normalized_text:
                remaining_ratio = len(remaining_text) / len(normalized_text)
            else:
                remaining_ratio = 0

            # Only remove if most of the text is the publication name
            # Less than 30% is non-source content
            if remaining_ratio < 0.3:
                logger.info(
                    f"Removing publication name (substring match): "
                    f"'{source_name}' found in '{text}'"
                )
                return ""

        # Check if text is contained within source name (reverse match)
        if normalized_text in normalized_source:
            logger.info(
                f"Removing publication name (reverse match): "
                f"'{text}' found in '{source_name}'"
            )
            return ""

        # NEW: Smart partial removal for "Name Publication" patterns
        source_words = normalized_source.split()
        text_words = normalized_text.split()

        # If source has multiple words, try to identify and remove
        # just the publication part
        if len(source_words) > 1 and len(text_words) > 1:
            matching_words = []
            for word in source_words:
                if word in text_words:
                    matching_words.append(word)

            match_ratio = len(matching_words) / len(source_words)

            # If we have a good match ratio, try to remove the publication
            # words
            if match_ratio > 0.6:  # 60% of source words found in text
                # Remove the matching words from the text, but be smarter about it
                # First, let's work with the original text to preserve
                # formatting
                original_words = text.split()
                remaining_words = []

                # Normalize source words for comparison (remove all punctuation)
                normalized_source_words = [
                    re.sub(r"[^\w\s]", "", w.lower()) for w in source_words
                ]

                for word in original_words:
                    word_normalized = re.sub(r"[^\w\s]", "", word.lower())
                    # Skip this word if it matches any source word
                    if word_normalized not in normalized_source_words:
                        remaining_words.append(word)

                # Only return the remaining words if we have something left
                # that looks like a name
                if remaining_words:
                    result = " ".join(remaining_words).strip()

                    # Clean up any remaining email addresses
                    result = re.sub(
                        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b",
                        "",
                        result,
                    )
                    result = re.sub(r"\s+", " ", result).strip()

                    if result:
                        logger.info(
                            f"Removing publication words "
                            f"(word match {match_ratio:.2f}): "
                            f"'{text}' -> '{result}'"
                        )
                        return result
                    else:
                        logger.info(
                            f"Removing entire text "
                            f"(word match {match_ratio:.2f}): "
                            f"'{text}' matches '{source_name}'"
                        )
                        return ""
                else:
                    logger.info(
                        f"Removing entire text "
                        f"(word match {match_ratio:.2f}): "
                        f"'{text}' matches '{source_name}'"
                    )
                    return ""

        # Additional patterns for common publication naming
        # Check for pattern like "Name Publication" where Publication matches
        # source
        if len(text_words) >= 2:
            # Last word(s) might be publication name
            last_word = text_words[-1]
            if len(text_words) >= 2:
                last_two_words = " ".join(text_words[-2:])
            else:
                last_two_words = ""

            # Check if last word has high similarity to any word in source
            for source_word in source_words:
                if len(source_word) > 3:  # Skip short words
                    matcher = SequenceMatcher(None, source_word, last_word)
                    word_similarity = matcher.ratio()
                    if word_similarity > 0.8:
                        # Remove the publication word(s) and return just the
                        # name part
                        name_part = " ".join(text_words[:-1]).strip()
                        if name_part:
                            # Re-capitalize properly
                            name_part = " ".join(
                                word.title() for word in name_part.split()
                            )
                            logger.info(
                                f"Removing publication suffix "
                                f"'{last_word}' (similarity: "
                                f"{word_similarity:.2f})"
                            )
                            return name_part

            # Check last two words against source
            normalized_two = normalize_for_comparison(last_two_words)
            matcher = SequenceMatcher(None, normalized_source, normalized_two)
            two_word_similarity = matcher.ratio()
            if two_word_similarity > 0.7:
                name_part = " ".join(text_words[:-2]).strip()
                if name_part:
                    # Re-capitalize properly
                    name_part = " ".join(word.title() for word in name_part.split())
                    logger.info(
                        f"Removing publication suffix "
                        f"'{last_two_words}' (similarity: "
                        f"{two_word_similarity:.2f})"
                    )
                    return name_part

        # No match found - return original
        return text

    def _remove_patterns(self, text: str) -> str:
        """Remove unwanted patterns like emails, phones, etc."""
        # Skip byline extraction patterns
        for pattern in self.compiled_patterns[4:]:
            text = pattern.sub("", text)

        # Remove domain suffixes (e.g., "• @domain.com", "• .com")
        text = re.sub(r"\s*[•·]\s*@?\w*\.com\b.*$", "", text, flags=re.IGNORECASE)
        text = re.sub(
            r"\s*[•·]\s*@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}.*$", "", text, flags=re.IGNORECASE
        )

        # Remove trailing email domains and handles
        text = re.sub(r"\s*@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}.*$", "", text)
        text = re.sub(
            r"\s*\.\s*(com|org|net|edu|gov).*$", "", text, flags=re.IGNORECASE
        )

        # Remove parenthetical information
        text = re.sub(r"\([^)]*\)", "", text)

        # Remove bracketed information
        text = re.sub(r"\[[^\]]*\]", "", text)

        # Clean up extra spaces
        text = re.sub(r"\s+", " ", text).strip()

        return text

    def _identify_part_type(self, part: str) -> str:
        """
        Identify what type of content a comma-separated part contains.
        Returns: 'name', 'email', 'title', 'photo_credit', or 'mixed'
        """
        part = part.strip()
        if not part:
            return "empty"

        # Check for photo credits (e.g., "Photos Jeremy Jacob", "Photo by John
        # Doe")
        part_lower = part.lower()
        if (
            part_lower.startswith("photo ")
            or part_lower.startswith("photos ")
            or "photo by" in part_lower
            or "photos by" in part_lower
            or part_lower == "photo"
            or part_lower == "photos"
        ):
            return "photo_credit"

        # Check for email
        if "@" in part and "." in part:
            return "email"

        # Check for titles/journalism words. Trailing punctuation off first:
        # "Khqa Desk." read "desk." and missed "desk", so a newsroom's credit
        # classified as a person's name.
        part_words = [w.strip(".,;:") for w in part.lower().split()]
        part_words = [w for w in part_words if w]
        title_word_count = 0

        # Check for non-name contexts with Roman numerals
        if (
            len(part_words) == 2
            and part_words[0]
            in ["chapter", "section", "volume", "part", "book", "act", "scene"]
            and part_words[1]
            in ["ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x"]
        ):
            return "title"

        # A wire name counts against a name only beside a newsroom word.
        # "NPR Washington Desk" is a desk; "Madeline Fox" is a reporter at
        # KCUR, and "fox" alone is in WIRE_SERVICES.
        newsroom_word = any(word in self.JOURNALISM_NOUNS for word in part_words)

        for i, word in enumerate(part_words):
            is_title_word = False

            # Direct match for title/journalism words
            if (
                word in self.TITLES_TO_REMOVE
                or word in self.JOURNALISM_NOUNS
                or word in self.ORGANIZATION_PATTERNS
                or (newsroom_word and word in self.WIRE_SERVICES)
            ):
                is_title_word = True

            # Check for plural forms
            elif word.endswith("s") and (
                word[:-1] in self.TITLES_TO_REMOVE
                or word[:-1] in self.JOURNALISM_NOUNS
                or word[:-1] in self.ORGANIZATION_PATTERNS
            ):
                is_title_word = True

            # Check for common title modifiers
            elif word in [
                "senior",
                "junior",
                "lead",
                "chief",
                "managing",
                "executive",
                "associate",
                "assistant",
                "deputy",
                "acting",
                "interim",
                "co",
            ]:
                is_title_word = True

            # Check for numbers (indicating positions/levels)
            # But exclude Roman numerals when they appear as name suffixes
            elif word.isdigit() or (
                word in ["ii", "iii", "iv", "v", "vi", "vii", "vii", "viii", "ix", "x"]
                and not (i == len(part_words) - 1 and len(part_words) <= 3)
            ):
                is_title_word = True  # Numbers are often part of titles

            # Check for ordinal indicators
            elif word.endswith(("st", "nd", "rd", "th")) and word[:-2].isdigit():
                is_title_word = True  # Ordinals are often part of titles

            if is_title_word:
                title_word_count += 1

        # Enhanced logic: check if this looks like a title phrase
        # Look for patterns like "2nd Assistant Editor", "Senior Editor II"
        has_title_pattern = False
        for i, word in enumerate(part_words):
            word_lower = word.lower()
            # If we find a clear title word, check surrounding context
            if (
                word_lower in self.TITLES_TO_REMOVE
                or word_lower in self.JOURNALISM_NOUNS
            ):
                has_title_pattern = True
                break

        # If we have title patterns and numbers/ordinals, it's likely all title
        if has_title_pattern and title_word_count >= len(part_words) * 0.6:
            return "title"  # If most words are titles/journalism terms, it's a title section
        if title_word_count >= len(part_words) / 2:
            return "title"

        # If it has some title words but not majority, it's mixed
        if title_word_count > 0:
            return "mixed"

        # Check if it looks like a name (2-3 capitalized words, no special
        # chars)
        if (
            len(part_words) <= 3
            and all(
                word.replace(".", "").replace("'", "").replace("-", "").isalpha()
                for word in part_words
            )
            and not any(
                word.lower() in self.TITLES_TO_REMOVE
                or word.lower() in self.JOURNALISM_NOUNS
                for word in part_words
            )
        ):
            return "name"

        # Default to mixed if unclear
        return "mixed"

    def _extract_authors(self, text: str) -> list[str]:
        """
        Extract author names from cleaned text.
        Uses type identification to distinguish names from emails, titles, etc.
        """
        # Remove social media patterns first
        social_patterns = [
            r"twitter:\s*@?\w+",
            r"facebook:\s*[\w./]+",
            r"instagram:\s*@?\w+",
            r"@\w+",
            r"\btwitter\b(?!\s+[A-Z][a-z]+)",
            r"\bfacebook\b",
            r"\binstagram\b",
            r"\blinkedin\b",
        ]

        for pattern in social_patterns:
            text = re.sub(pattern, "", text, flags=re.IGNORECASE)

        # Handle "and" separated authors (keep both)
        if " and " in text.lower():
            parts = re.split(r"\s+and\s+", text, flags=re.IGNORECASE)
            authors = []
            for part in parts:
                part = part.strip()
                if part:
                    # For "and" separated parts, recursively extract authors
                    # This handles cases like "NAME1 and NAME2, NAME1, NAME2"
                    part_authors = self._extract_authors(part)
                    if isinstance(part_authors, list) and len(part_authors) > 0:
                        # If it returned processed results, add them
                        if part_authors[0] == "__SMART_PROCESSED__":
                            # Smart processing can return multiple names
                            authors.extend(part_authors[1:])
                        else:
                            authors.extend(part_authors)
                    else:
                        # Simple case: just clean the name
                        cleaned = self._clean_author_name(part)
                        if cleaned.strip():
                            authors.append(cleaned)

            # Remove duplicates while preserving order
            seen = set()
            unique_authors = []
            for author in authors:
                author_clean = author.lower().strip()
                if author_clean not in seen:
                    seen.add(author_clean)
                    unique_authors.append(author)

            return unique_authors

        # Handle comma-separated or pipe-separated content with type identification
        # Support formats like "Name, Title" or "Name | Title | @Handle"
        has_comma = "," in text
        has_pipe = "|" in text

        if has_comma or has_pipe:
            # Choose the primary separator (prefer pipe if both exist)
            if has_pipe:
                separator = "|"
                parts = text.split("|")
            else:
                separator = ","
                parts = text.split(",")

            # Identify the type of each part
            part_types = []
            for part in parts:
                part_type = self._identify_part_type(part)
                part_types.append((part.strip(), part_type))

            # Special case: "Last, First" name format detection (only for
            # comma-separated)
            if (
                separator == ","
                and len(parts) == 2
                and len(part_types) == 2
                and all(ptype == "name" for _, ptype in part_types)
            ):
                first_part = part_types[0][0]  # Potential last name
                second_part = part_types[1][0]  # Potential first name(s)

                # Check if this looks like "Last, First" pattern
                first_part_words = first_part.split()
                second_part_words = second_part.split()

                # Last name should be 1 word, first name(s) should be 1-2 words
                if len(first_part_words) == 1 and 1 <= len(second_part_words) <= 2:
                    # This looks like "Last, First" - reorder to "First Last"
                    reordered_name = f"{second_part} {first_part}"
                    logger.debug(
                        f"Detected 'Last, First' format: '{text}' -> '{reordered_name}'"
                    )
                    return [reordered_name]

            # Count different types
            non_name_count = sum(
                1
                for _, ptype in part_types
                if ptype in ["email", "title", "photo_credit"]
            )

            # Smart processing: if we have multiple non-name parts,
            # extract just the name part(s)
            condition = non_name_count >= 2 or (non_name_count >= 1 and len(parts) >= 3)
            if condition:
                # Find parts that are clearly names (not photo credits)
                name_parts = [part for part, ptype in part_types if ptype == "name"]

                if name_parts:
                    # Return ALL clear names, not just the first one
                    return ["__SMART_PROCESSED__"] + name_parts
                else:
                    # If no clear names, take the first part that's not
                    # email/title/photo_credit
                    for part, ptype in part_types:
                        if ptype not in ["email", "title", "photo_credit"] and part:
                            return ["__SMART_PROCESSED__", part]

                    # If all parts are email/title/photo_credit, return empty list
                    # This handles cases like "Senior Editor II, Managing
                    # Director III"
                    return ["__SMART_PROCESSED__"]

            # If not using smart processing, handle normally
            # Keep parts that are names or mixed (not email/title/photo_credit)
            authors = []
            for part, ptype in part_types:
                if ptype in ["name", "mixed"] and part:
                    # For mixed types that might contain person + organization,
                    # try to filter out organization words
                    if ptype == "mixed":
                        filtered_part = self._filter_organization_words(part)
                        if filtered_part.strip():  # Only add if something remains
                            authors.append(filtered_part)
                    else:
                        authors.append(part)

            if authors:
                # Apply deduplication to all comma-separated results
                return self._deduplicate_authors(authors)

        # Default: return as single author, but only if it's not a title or
        # photo credit
        if text.strip():
            # Check if the entire text is just a title or photo credit
            text_type = self._identify_part_type(text)
            if text_type in ["title", "photo_credit"]:
                return []  # Don't return titles or photo credits as names

            # For mixed content, try to filter organization words
            if text_type == "mixed":
                filtered_text = self._filter_organization_words(text)
                if filtered_text.strip():
                    return [filtered_text]
                else:
                    return []  # Nothing left after filtering

            return [text]
        else:
            return []

    def _filter_organization_words(self, text: str) -> str:
        """
        Remove organization/publication words from mixed person/org text.
        # Priority order:
        # 1. Check for recognized organizations/publications using n-gram
        # 2. Use database-informed person name detection
        # 3. Apply individual word filtering as fallback

        Args:
            text: Text that might contain person + organization words

        Returns:
            Text with organization words filtered out
        """
        if not text:
            return ""

        words = text.split()
        publication_names = self.get_publication_names()
        organization_names = self.get_organization_names()

        # Combine all organization names for matching
        all_org_names = set()
        all_org_names.update(publication_names)
        all_org_names.update(organization_names)
        all_org_names.update(self.WIRE_SERVICES)  # Add wire services!

        # Convert to lowercase for case-insensitive matching
        org_names_lower = {name.lower() for name in all_org_names}

        # STEP 1: ORGANIZATION/PUBLICATION DETECTION (Priority)
        # Check for complete publication/organization matches first
        text_lower = text.lower()
        text_words = text_lower.split()
        spans_to_remove = []

        # Check for multi-word organization matches ONLY (minimum 2 words)
        # Single-word matches will be handled in STEP 3 after person name
        # protection
        for org_name in org_names_lower:
            org_words = org_name.split()
            if len(org_words) >= 2:  # Require at least 2 words
                # Strategy 1: Try exact match first
                for start_idx in range(len(text_words) - len(org_words) + 1):
                    end_idx = start_idx + len(org_words)
                    text_ngram = text_words[start_idx:end_idx]
                    if text_ngram == org_words:
                        # Calculate character positions for span removal
                        words_before = text_words[:start_idx]
                        char_start = len(" ".join(words_before))
                        if words_before:  # Add space if there are words before
                            char_start += 1

                        # Calculate end position
                        matched_text = " ".join(text_ngram)
                        char_end = char_start + len(matched_text)

                        spans_to_remove.append((char_start, char_end))

                        # Track if this was a wire service
                        if org_name in {ws.lower() for ws in self.WIRE_SERVICES}:
                            # Find the original wire service name and normalize
                            # it
                            for service in self.WIRE_SERVICES:
                                if service.lower() == org_name:
                                    normalized_service = self._normalize_wire_service(
                                        service
                                    )
                                    self._detected_wire_services.append(
                                        normalized_service
                                    )
                                    break

                # Strategy 2: Check if text contains a subsequence of org words
                # (e.g., "missouri independent" matches "the missouri independent")
                if len(org_words) >= 3:  # Only for longer organization names
                    # Try all contiguous subsequences of length 2+
                    for subseq_len in range(2, len(org_words)):
                        max_start = len(org_words) - subseq_len + 1
                        for subseq_start in range(max_start):
                            subseq_end = subseq_start + subseq_len
                            org_subseq = org_words[subseq_start:subseq_end]

                            # Check if this subsequence appears in text
                            subseq_max_start = len(text_words) - len(org_subseq) + 1
                            for start_idx in range(subseq_max_start):
                                end_idx = start_idx + len(org_subseq)
                                text_ngram = text_words[start_idx:end_idx]
                                if text_ngram == org_subseq:
                                    # Calculate character positions
                                    words_before = text_words[:start_idx]
                                    char_start = len(" ".join(words_before))
                                    if words_before:
                                        char_start += 1

                                    matched_text = " ".join(text_ngram)
                                    char_end = char_start + len(matched_text)

                                    spans_to_remove.append((char_start, char_end))

        # Apply organization removal spans (prioritized)
        if spans_to_remove:
            # Sort spans by start position (reverse order for safe removal)
            spans_to_remove.sort(key=lambda x: x[0], reverse=True)
            result_text = text

            for start, end in spans_to_remove:
                result_text = result_text[:start] + result_text[end:]

            # Clean up extra spaces
            result_text = re.sub(r"\s+", " ", result_text).strip()

            # If we removed organizations and have something left, return it
            if result_text:
                return result_text
            else:
                # If removing organizations left nothing, return empty
                return ""

        # STEP 2: DATABASE-INFORMED PERSON NAME DETECTION
        # Get known name patterns from database to inform protection
        known_name_patterns = self._get_known_name_patterns()
        protected_spans = []

        # Check if beginning looks like a known person name pattern
        if len(text_words) >= 2:
            for name_len in [3, 2]:  # Check 3 words first, then 2
                if len(text_words) >= name_len:
                    potential_name = text_words[:name_len]

                    # Check if this matches known name patterns
                    if self._matches_known_name_pattern(
                        potential_name, known_name_patterns
                    ):
                        # Calculate character span for this name
                        name_text = " ".join(words[:name_len])
                        char_end = len(name_text)
                        protected_spans.append((0, char_end))
                        break  # Use the longer name if found

                    # Fallback: basic person name heuristics
                    looks_like_person = True

                    for i, word in enumerate(potential_name):
                        original_word = words[i] if i < len(words) else ""

                        # Must be alphabetic (allow apostrophes, hyphens)
                        clean_word = word.replace("'", "").replace("-", "")
                        if not clean_word.isalpha():
                            looks_like_person = False
                            break

                        # Must be capitalized in original
                        if not (original_word and original_word[0].isupper()):
                            looks_like_person = False
                            break

                        # Must not be an obvious organization word
                        if (
                            word in self.ORGANIZATION_PATTERNS
                            or word in self.JOURNALISM_NOUNS
                            or word in self.TITLES_TO_REMOVE
                        ):
                            looks_like_person = False
                            break

                    if looks_like_person:
                        # Calculate character span for this name
                        name_text = " ".join(words[:name_len])
                        char_end = len(name_text)
                        protected_spans.append((0, char_end))
                        break  # Use the longer name if found

        # STEP 3: INDIVIDUAL WORD FILTERING (Fallback)
        # If no organizations were removed and no person names protected,
        # apply individual word filtering including single-word wire services
        filtered_words = []
        wire_services_lower = {name.lower() for name in self.WIRE_SERVICES}

        # The names STEP 2 protected, as words.
        #
        # `protected_spans` was built above and then never read, so this
        # filter ran over names the code had already decided were people.
        # `WIRE_SERVICES` holds bare brand tokens -- "fox", "ap", "nbc",
        # "abc", "cbs", "hearst" -- and every one of those is also a
        # surname. "Jeffrey Fox" of The Examiner lost his surname on 371
        # articles: the byline was stored as "Jeffrey" and each story was
        # excluded as wire syndicated by "fox". Madeline Fox at KCUR and
        # Molly Fox at the Columbia Missourian went the same way, 460
        # articles in all.
        #
        # A word inside a protected name is a name. The brand is still
        # matched everywhere else, including as part of a multi-word
        # service ("Fox News"), which STEP 2 handles before this runs.
        protected_words: set[str] = set()
        for start, end in protected_spans:
            for name_word in " ".join(words)[start:end].split():
                protected_words.add(name_word.lower().strip())

        for word in words:
            word_lower = word.lower().strip()

            # Check if this word is a wire service
            if word_lower in wire_services_lower and word_lower not in protected_words:
                # Track removed wire service with normalization
                # Find the original service name from WIRE_SERVICES
                for service in self.WIRE_SERVICES:
                    if service.lower() == word_lower:
                        normalized_service = self._normalize_wire_service(service)
                        self._detected_wire_services.append(normalized_service)
                        break
                continue  # Skip this word

            # Skip obvious organization patterns, journalism terms
            if (
                word_lower not in self.ORGANIZATION_PATTERNS
                and word_lower not in self.WIRE_SERVICE_PARTIALS
                and word_lower not in self.JOURNALISM_NOUNS
                and word_lower not in self.TITLES_TO_REMOVE
            ):
                filtered_words.append(word)

        return " ".join(filtered_words).strip()

    def _get_known_name_patterns(self) -> dict[str, int]:
        """
        Get patterns of known person names from the database.
        Returns dictionary with pattern -> frequency count.
        """
        try:
            import sqlite3

            db_path = "data/mizzou.db"

            # Query for existing clean author names to build patterns
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()

            # Get clean author names from the database
            cursor.execute("""
                SELECT clean_authors FROM articles
                WHERE clean_authors IS NOT NULL
                AND clean_authors != '[]'
                AND clean_authors != ''
            """)

            name_patterns = {}
            for (clean_authors_json,) in cursor.fetchall():
                try:
                    import json

                    authors = json.loads(clean_authors_json)
                    for author in authors:
                        if isinstance(author, str) and author.strip():
                            # Extract patterns: first name, last name, etc.
                            words = author.strip().split()
                            if len(words) >= 2:
                                # Pattern: first + last name
                                first_lower = words[0].lower()
                                last_lower = words[-1].lower()
                                pattern = f"{first_lower}_{last_lower}"
                                name_patterns[pattern] = (
                                    name_patterns.get(pattern, 0) + 1
                                )

                                # Pattern: first name frequency
                                first_pattern = f"first_{first_lower}"
                                name_patterns[first_pattern] = (
                                    name_patterns.get(first_pattern, 0) + 1
                                )

                                # Pattern: last name frequency
                                last_pattern = f"last_{last_lower}"
                                name_patterns[last_pattern] = (
                                    name_patterns.get(last_pattern, 0) + 1
                                )

                except (json.JSONDecodeError, TypeError):
                    continue

            conn.close()
            return name_patterns

        except Exception:
            # Return empty dict if database access fails
            return {}

    def _matches_known_name_pattern(
        self, potential_name: list[str], known_patterns: dict[str, int]
    ) -> bool:
        """
        Check if potential name matches patterns from known authors.

        Args:
            potential_name: List of words that might form a person name
            known_patterns: Dictionary of known name patterns with frequencies

        Returns:
            True if this looks like a known person name pattern
        """
        if not potential_name or not known_patterns:
            return False

        # Check for exact name pattern match
        if len(potential_name) >= 2:
            first_word = potential_name[0].lower()
            last_word = potential_name[-1].lower()

            # Check if we've seen this first+last combination before
            full_pattern = f"{first_word}_{last_word}"
            if full_pattern in known_patterns and known_patterns[full_pattern] >= 2:
                return True

            # Check if first name appears frequently
            first_pattern = f"first_{first_word}"
            if first_pattern in known_patterns and known_patterns[first_pattern] >= 5:
                return True

            # Check if last name appears frequently
            last_pattern = f"last_{last_word}"
            if last_pattern in known_patterns and known_patterns[last_pattern] >= 3:
                return True

        return False

    def _clean_author_name(self, name: str) -> str:
        """Clean an individual author name."""
        if not name:
            return ""

        # First decode any HTML entities
        import html

        name = html.unescape(name)

        # Check if this name is actually a publication name
        if self._is_publication_name(name):
            return ""  # Filter out publication names

        # A broadcaster's call letters are an outlet, not an author: as a part
        # of their own (`Jana Rose Schleis, KBIA`) or on the end of the name
        # (`Jacob Richey KOMU`, `Jana Rose Schleis via KBIA`).
        if self._is_call_letters(name):
            return ""
        name = self._drop_trailing_call_letters(name)

        # Check if this name is a continuous URL string
        if self._is_url_fragment(name):
            return ""  # Filter out actual URL strings

        # Clean up separators and trailing URL-like fragments
        # Split on common separators and keep only the name part
        import re

        separators = [
            r"\s*•\s*",
            r"\s*\|\s*",
            r"\s*~\s*",
            r"\s*–\s*",
            r"\s*—\s*",
            r"\s*-\s*(?=\w+\s*\.|\.)",
            r"\s*,\s*(?=\.)",
            r"\s+(?=\.com|\.org|\.net|\.edu)",
        ]

        cleaned_name = name
        for separator in separators:
            parts = re.split(separator, cleaned_name, flags=re.IGNORECASE)
            if len(parts) > 1:
                # Take the first part if it looks like a name
                first_part = parts[0].strip()
                words = first_part.split()
                if len(words) >= 2 and all(
                    word.replace(".", "").replace("'", "").replace("-", "").isalpha()
                    for word in words
                    if word
                ):
                    # Preserve original casing when available, otherwise
                    # normalize to title case so lowercase bylines still pass.
                    if not all(
                        word[0].isupper()
                        for word in words
                        if word and word[0].isalpha()
                    ):
                        cleaned_name = " ".join(word.title() for word in words)
                    else:
                        cleaned_name = first_part
                    break

        # Handle mixed person/organization cases
        cleaned = self._filter_organization_words(cleaned_name)

        # Remove common patterns like ", Title", ", Title Title", etc.
        # This handles cases like "Mike Wilson, News Editors"
        comma_split = cleaned.split(",", 1)
        if len(comma_split) == 2:
            main_name = comma_split[0].strip()
            title_part = comma_split[1].strip()

            # Check if the title part contains only title words or journalism
            # nouns
            title_words = title_part.lower().split()
            is_all_titles = True
            for word in title_words:
                if (
                    word not in self.TITLES_TO_REMOVE
                    and word not in self.JOURNALISM_NOUNS
                ):
                    is_all_titles = False
                    break

            if is_all_titles:
                cleaned = main_name
            else:
                cleaned = name  # Keep original if not all title words

        # Remove titles and job descriptions using the compiled pattern
        cleaned = self.title_pattern.sub(" ", cleaned)

        # Remove extra whitespace
        cleaned = re.sub(r"\s+", " ", cleaned).strip()

        # Handle name capitalization
        cleaned = self._normalize_capitalization(cleaned)

        # Remove leading/trailing non-letter characters, but preserve quotes
        # around nicknames
        # First, check if we have quoted nicknames that should be preserved
        has_quoted_nickname = re.search(r'"[^"]+\"', cleaned)

        if not has_quoted_nickname:
            # Only remove leading/trailing punctuation if no quoted nicknames
            cleaned = re.sub(r"^[^a-zA-Z]+|[^a-zA-Z\s\'.-]+$", "", cleaned)
        else:
            # More conservative cleanup - only remove obvious junk
            cleaned = re.sub(r'^[^\w"\']+|[^\w"\'.]+$', "", cleaned)

        return cleaned.strip()

    def _normalize_capitalization(self, name: str) -> str:
        """Normalize name capitalization."""
        if not name:
            return ""

        # Always normalize - handle special cases for names
        words = name.split()
        normalized = []

        for word in words:
            # Handle prefixes like 'de', 'von', 'van', etc.
            if word.lower() in [
                "de",
                "da",
                "del",
                "della",
                "von",
                "van",
                "der",
                "le",
                "la",
                "du",
            ]:
                normalized.append(word.lower())
            # Handle suffixes like Jr., Sr., III - always normalize these
            elif word.lower().rstrip(".") in ["jr", "sr", "ii", "iii", "iv"]:
                base_word = word.lower().rstrip(".")
                if base_word in ["ii", "iii", "iv"]:
                    # Roman numerals should be uppercase
                    suffix = "." if word.endswith(".") else ""
                    normalized.append(base_word.upper() + suffix)
                else:
                    # Jr, Sr should be title case
                    suffix = "." if word.endswith(".") else ""
                    normalized.append(base_word.title() + suffix)
            # Handle hyphenated names
            elif "-" in word:
                parts = word.split("-")
                normalized.append("-".join(part.title() for part in parts))
            else:
                # Apply title case if the word is all caps or all lowercase
                if word.isupper() or word.islower():
                    normalized.append(word.title())
                else:
                    # Keep existing capitalization for mixed case
                    normalized.append(word)

        return " ".join(normalized)

    def _deduplicate_authors(self, authors: list[str]) -> list[str]:
        """Remove duplicate author names, preferring non-hyphenated versions."""
        if not authors:
            return []

        deduplicated = []

        # First pass: identify hyphen/space variants
        author_groups = {}  # Maps normalized name to list of variants

        for author in authors:
            if not author:
                continue

            # Create a key that treats hyphens and spaces as equivalent
            hyphen_normalized = re.sub(r"[\s\-–—]+", "", author.lower())

            if hyphen_normalized not in author_groups:
                author_groups[hyphen_normalized] = []
            author_groups[hyphen_normalized].append(author)

        # Second pass: for each group, prefer the version without hyphens
        for normalized_key, variants in author_groups.items():
            if len(variants) == 1:
                # Only one variant, keep it
                deduplicated.append(variants[0])
            else:
                # Multiple variants - prefer the one without hyphens
                non_hyphenated = [
                    v
                    for v in variants
                    if "-" not in v and "–" not in v and "—" not in v
                ]

                if non_hyphenated:
                    # Prefer the first non-hyphenated version
                    deduplicated.append(non_hyphenated[0])
                else:
                    # All have hyphens, keep the first one
                    deduplicated.append(variants[0])

        return deduplicated

    def _validate_authors(self, authors: list[str]) -> list[str]:
        """Validate author names and filter out invalid entries."""
        valid_authors = []

        for author in authors:
            if not author:
                continue

            # Must have at least 2 characters
            if len(author) < 2:
                continue

            # Must contain at least one letter
            if not re.search(r"[a-zA-Z]", author):
                continue

            # Reject if it's just a single word that looks like a title or
            # journalism term
            words = author.split()
            if len(words) == 1:
                word_lower = words[0].lower()
                if (
                    word_lower in self.TITLES_TO_REMOVE
                    or word_lower in self.JOURNALISM_NOUNS
                ):
                    continue

            # Reject common non-name patterns
            if re.match(r"^(staff|the|by|and|with|for|at|of)$", author.lower()):
                continue

            # Reject if it's too long (likely not a name)
            if len(author) > 100:
                continue

            valid_authors.append(author)

        return valid_authors

    def _format_result(self, authors: list[str], return_json: bool) -> list[str] | dict:
        """Format the final result as array or JSON."""
        # A TEAM IS NOT A BYLINE, and the part classifier already says so:
        # "ABC 17 News Team" is a title, not a name. It reached the corpus
        # anyway because the wire path hands back the credit it matched
        # verbatim, past the classifier every other author goes through.
        # Checked here, at the one exit, and not earlier on the text: "CNN
        # Newsource Staff" is also the evidence that the story is CNN copy,
        # and wire detection has to have read it first.
        authors = [a for a in authors or [] if self._identify_part_type(a) != "title"]
        # FINAL STEP: Remove any duplicates that made it through
        if authors:
            seen = set()
            deduplicated_authors = []
            for author in authors:
                if author and author.strip():
                    author_normalized = author.strip().lower()
                    if author_normalized not in seen:
                        seen.add(author_normalized)
                        deduplicated_authors.append(author.strip())
            authors = deduplicated_authors

        # Deduplicate wire services and filter out source matches
        unique_wire_services = []
        seen_services = set()
        for service in self._detected_wire_services:
            service_normalized = service.lower().strip()
            if service_normalized not in seen_services:
                # Check if this wire service matches the source name
                # (indicating local content)
                if hasattr(self, "_current_source_name") and self._current_source_name:
                    if self._is_wire_service_from_own_source(
                        service, self._current_source_name
                    ):
                        # This is local content, not wire content - skip it
                        continue

                seen_services.add(service_normalized)
                unique_wire_services.append(service)

        # CRITICAL FIX: Remove wire service names from authors when wire
        # content is detected
        if unique_wire_services:
            # Create a set of all wire service variations for filtering
            wire_service_names = set()
            for service in unique_wire_services:
                wire_service_names.add(service.lower().strip())
                # Also add common variations
                if service.lower() == "the associated press":
                    wire_service_names.update(["associated press", "ap"])
                elif service.lower() == "cnn newssource":
                    wire_service_names.update(["cnn", "cnn newsource"])
                elif service.lower() == "abc news":
                    wire_service_names.update(["abc"])
                elif service.lower() == "states newsroom":
                    # Include common States Newsroom affiliate names (e.g., Kansas Reflector)
                    wire_service_names.update(
                        [
                            "kansas reflector",
                            "the kansas reflector",
                            "kansasreflector",
                            "states newsroom",
                        ]
                    )

            # Filter out wire service names from authors
            filtered_authors = []
            for author in authors:
                author_normalized = author.lower().strip()
                if author_normalized not in wire_service_names:
                    filtered_authors.append(author)

            authors = filtered_authors

        if return_json:
            return {
                "authors": authors,
                "count": len(authors),
                "primary_author": authors[0] if authors else None,
                "has_multiple_authors": len(authors) > 1,
                "wire_services": unique_wire_services,
                "is_wire_content": len(unique_wire_services) > 0,
                "primary_wire_service": (
                    unique_wire_services[0] if unique_wire_services else None
                ),
            }
        else:
            # Return array for normalized individual names (better for DB
            # operations)
            return authors

    def get_detected_wire_services(self) -> list[str]:
        """
        Get list of wire services detected in the last cleaning operation.

        Returns:
            List of wire service names that were removed from byline
        """
        return list(self._detected_wire_services)

    def get_primary_wire_service(self) -> str | None:
        """
        Get the primary (first detected) wire service from last cleaning.

        Returns:
            Primary wire service name or None if no wire services detected
        """
        return self._detected_wire_services[0] if self._detected_wire_services else None

    def clean_bulk_bylines(
        self, bylines: list[str], return_json: bool = False
    ) -> list[str | dict]:
        """
        Clean multiple bylines in bulk.

        Args:
            bylines: List of raw byline strings
            return_json: If True, return structured JSON for each

        Returns:
            List of cleaned bylines (strings or JSON objects)
        """
        return [self.clean_byline(byline, return_json) for byline in bylines]

    def get_publication_names(
        self,
        force_refresh: bool = False,
    ) -> set:  # pragma: no cover
        """
        Get comprehensive list of publication names from database.

        Args:
            force_refresh: Force refresh of cache even if still valid

        Returns:
            Set of normalized publication names for filtering
        """
        import time

        from sqlalchemy import text

        from src.models.database import DatabaseManager, safe_session_execute

        # Check if cache is still valid (refresh every 1 hour)
        current_time = time.time()
        cache_age = 3600  # 1 hour in seconds

        if (
            not force_refresh
            and self._publication_cache is not None
            and self._publication_cache_timestamp is not None
            and current_time - self._publication_cache_timestamp < cache_age
        ):
            return self._publication_cache

        # Fetch fresh data from database
        publication_names = set()
        call_letters: set[str] = set()

        try:
            db = DatabaseManager()
            session = db.session

            # Get all canonical names from sources
            result = safe_session_execute(
                session,
                text("""
                SELECT DISTINCT canonical_name
                FROM sources
                WHERE canonical_name IS NOT NULL
                AND canonical_name != ''
            """),
            )

            for row in result:
                canonical_name = row[0]
                if canonical_name:
                    # Add full name
                    publication_names.add(canonical_name.lower().strip())
                    if self.CALL_LETTERS.match(canonical_name.strip()):
                        call_letters.add(canonical_name.strip().lower())

                    # Add individual words for partial matching
                    words = canonical_name.lower().split()
                    for word in words:
                        # Only add significant words (3+ chars, not common)
                        common_words = {
                            "the",
                            "and",
                            "news",
                            "daily",
                            "county",
                            "city",
                            "post",
                            "times",
                            "press",
                            "herald",
                            "tribune",
                            "gazette",
                            "journal",
                            "review",
                        }
                        if len(word) >= 3 and word not in common_words:
                            publication_names.add(word)

            session.close()

        except Exception as e:
            logger.warning(f"Failed to load publication names: {e}")
            # Fallback to wire services if database fails
            publication_names = set(self.WIRE_SERVICES)

        # Cache the results
        self._publication_cache = publication_names
        self._publication_cache_timestamp = current_time
        self._call_letters_cache = call_letters

        logger.info(f"Loaded {len(publication_names)} publication names")
        return publication_names

    def refresh_publication_cache(self):
        """Force refresh of publication name cache."""
        self.get_publication_names(force_refresh=True)

    def get_organization_names(
        self,
        force_refresh: bool = False,
    ) -> set:  # pragma: no cover
        """
        Get organization names from gazetteer table for filtering.

        Args:
            force_refresh: Force refresh of cache even if still valid

        Returns:
            Set of normalized organization names for filtering
        """
        import time

        from src.models.database import DatabaseManager, safe_session_execute

        current_time = time.time()
        cache_duration = 3600  # 1 hour

        # Check cache validity
        if (
            not force_refresh
            and hasattr(self, "_organization_cache")
            and hasattr(self, "_organization_cache_timestamp")
            and self._organization_cache_timestamp is not None
            and (current_time - self._organization_cache_timestamp) < cache_duration
        ):
            return self._organization_cache

        organization_names = set()

        try:
            db_manager = DatabaseManager()
            from sqlalchemy import text

            # Query gazetteer for organization-type entities
            query = text("""
                SELECT DISTINCT name FROM gazetteer
                WHERE category IN (
                    'schools',
                    'government',
                    'healthcare',
                    'businesses'
                )
                AND name IS NOT NULL
                """)

            result = safe_session_execute(db_manager.session, query)
            for row in result:
                name = row[0]
                if name and len(name.strip()) >= 3:
                    # Add full name
                    organization_names.add(name.lower().strip())

                    # Add individual significant words
                    words = name.lower().split()
                    for word in words:
                        # Only add significant organizational words
                        common_words = {
                            "the",
                            "and",
                            "of",
                            "for",
                            "at",
                            "in",
                            "on",
                            "to",
                            "center",
                            "department",
                            "office",
                            "services",
                        }
                        if len(word) >= 4 and word not in common_words:
                            organization_names.add(word)

            db_manager.close()

        except Exception as e:
            logger.warning(f"Failed to load organization names: {e}")
            # Fallback to empty set if database fails
            organization_names = set()

        # Cache the results
        self._organization_cache = organization_names
        self._organization_cache_timestamp = current_time

        logger.info(
            "Loaded %s organization names from gazetteer",
            len(organization_names),
        )
        return organization_names

    #: A source named by its call letters: K or W and two to four more
    #: capitals, as `sources.canonical_name` holds it (KBIA, KOMU, KQTV, KOAM).
    CALL_LETTERS = re.compile(r"^[KW][A-Z]{2,4}$")

    def get_call_letters(self) -> set[str]:
        """The sources named by call letters, lower-cased."""
        self.get_publication_names()
        return self._call_letters_cache

    def _is_call_letters(self, text: str) -> bool:
        """`KBIA` (or `Kbia`, as a stored byline title-cases it) is a source.

        `_is_publication_name` never filters one word, so that a surname like
        Prince survives -- and call letters are one word. On 2026-12-08, 46
        stories carried a station as a second author: "Jana Rose Schleis,
        Kbia" on the Columbia Missourian and Boone County Journal copies of
        KBIA's reporting, "Payton Williams, Koam", "Jacob Richey Komu". The
        test is the SOURCE's name, written in call letters in `sources`, not
        the byline's case: a byline is often title-cased by the time it is
        stored, and a surname is never a source's call letters.
        """
        word = (text or "").strip().strip(".,;|").lower()
        return bool(word) and word in self.get_call_letters()

    def _drop_trailing_call_letters(self, name: str) -> str:
        """`Jacob Richey KOMU` -> `Jacob Richey`; `... via KBIA` too.

        Only with two or more words left, so a name is never emptied here.
        """
        words = name.split()
        if len(words) >= 3 and self._is_call_letters(words[-1]):
            words = words[:-1]
            # and what joined it to the name: `Najifa Farhat / Kbia`, `Steve
            # Kraske - Kcur` left "Najifa Farhat /" and "Steve Kraske -"
            # behind in the first dry run of the stored-byline repair
            while len(words) >= 3 and words[-1].lower() in self._CALL_LETTERS_JOINS:
                words = words[:-1]
            return " ".join(words)
        return name

    #: What stands between a name and the call letters after it.
    _CALL_LETTERS_JOINS = frozenset({"via", "/", "|", "-", "\u2013", "\u2014", "for"})

    def _is_publication_name(self, text: str) -> bool:
        """
        Check if text matches any known publication name or organization.
        Publication names are typically binomial n-grams (multiple words).
        Single words should NOT be filtered as publication names.

        Args:
            text: Text to check

        Returns:
            True if text appears to be a publication name or organization
        """
        if not text or len(text.strip()) < 3:
            return False

        normalized_text = text.lower().strip()
        words = normalized_text.split()

        # CRITICAL: Publication names are binomial n-grams (multiple words)
        # Single words like "Prince", "McDonald's" should NOT be filtered
        # Only consider multi-word phrases as potential publication names
        if len(words) < 2:
            return False

        publication_names = self.get_publication_names()
        organization_names = self.get_organization_names()

        # IMPORTANT: If text contains commas, it's likely mixed content
        # Don't filter out comma-separated content at this stage
        if "," in normalized_text:
            return False

        # Check exact match in publications (only for multi-word phrases)
        if normalized_text in publication_names:
            return True

        # Check exact match in organizations (only for multi-word phrases)
        if normalized_text in organization_names:
            return True

        # Check wire service partials (only for multi-word phrases)
        if normalized_text in self.WIRE_SERVICE_PARTIALS:
            return True

        # Check if it's an organization (contains organization keywords)
        org_word_count = sum(1 for word in words if word in self.ORGANIZATION_PATTERNS)

        # If >40% of words are organization-related, it's likely an org
        if len(words) > 0 and org_word_count / len(words) > 0.4:
            return True

        # Check if text is mostly publication words
        pub_word_count = sum(1 for word in words if word in publication_names)

        # If >60% of words are publication-related, consider it publication
        if len(words) > 0 and pub_word_count / len(words) > 0.6:
            return True

        return False

    def _is_url_fragment(self, text: str) -> bool:
        """
        Check if text appears to be a continuous URL string.
        Only detects actual URLs, not spaced-out fragments like ". Com".

        Args:
            text: Text to check

        Returns:
            True if text appears to be a continuous URL string
        """
        if not text or len(text.strip()) < 3:
            return False

        text_clean = text.strip()

        # If there are multiple spaces, it's not a continuous URL
        if "  " in text_clean or text_clean.count(" ") > 1:
            return False

        # Remove single spaces for checking (like "site .com" -> "site.com")
        text_no_spaces = text_clean.replace(" ", "").lower()

        # URL patterns that indicate continuous URL strings
        import re

        url_patterns = [
            r"^https?://",  # http:// or https://
            r"^www\.",  # starts with www.
            r"^\w+\.\w{2,4}$",  # domain.tld format
            r"^\w+\.\w+\.\w{2,4}$",  # subdomain.domain.tld
            r"\.com$|\.org$|\.net$|\.edu$|\.gov$",  # ends with common TLD
        ]

        for pattern in url_patterns:
            if re.search(pattern, text_no_spaces):
                return True

        # Special case: malformed URLs with extra dots (like "Www..Com")
        # But only if it's a continuous string without spaces
        if (
            len(text_clean.split()) <= 1
            and "www" in text_no_spaces
            and text_no_spaces.count(".") >= 2
        ):
            return True

        return False

    def _extract_name_from_url_fragment(self, text: str) -> str:
        """
        Extract valid name from text containing both names and URL fragments.
        For cases like "Jack Silberberg • .Com", extract "Jack Silberberg".

        Args:
            text: Text that may contain both valid names and URL fragments

        Returns:
            Cleaned text with URL fragments removed, or empty if no valid name
        """
        if not text or not text.strip():
            return ""

        import re

        # Split on separators that might separate names from URL fragments
        # Including bullets, dashes, pipes, unusual spacing, etc.
        separators = [
            r"\s*•\s*",  # bullet separator: "Name • .Com"
            r"\s*\|\s*",  # pipe separator: "Name | .Com"
            r"\s*-\s*",  # dash separator: "Name - .Com"
            r"\s*–\s*",  # en-dash separator: "Name – .Com"
            r"\s*—\s*",  # em-dash separator: "Name — .Com"
            r"\s*\.\s*(?=\.)",  # dot before URL: "Name . .Com"
            r"\s*,\s*(?=\w*\.)",  # comma before URL: "Name , .Com"
        ]

        original_text = text.strip()
        best_name = ""

        # Try each separator pattern
        for separator_pattern in separators:
            parts = re.split(separator_pattern, original_text)
            if len(parts) > 1:
                # Check each part to see if it's a valid name vs URL fragment
                for part in parts:
                    part = part.strip()
                    if not part:
                        continue

                    # Check if this part is a URL fragment
                    if self._is_url_fragment(part):
                        continue  # Skip URL fragments

                    # Check if this part looks like a valid name
                    # (2-3 words, mostly alphabetic, capitalized)
                    words = part.split()
                    if (
                        len(words) >= 2
                        and len(words) <= 4
                        and all(
                            word.replace(".", "")
                            .replace("'", "")
                            .replace("-", "")
                            .isalpha()
                            for word in words
                            if word
                        )
                        and all(
                            word[0].isupper()
                            for word in words
                            if word and word[0].isalpha()
                        )
                    ):
                        # This looks like a valid name - keep the longest one
                        if len(part) > len(best_name):
                            best_name = part

        # If we found a valid name through separation, return it
        if best_name:
            return best_name.strip()

        # Fallback: if the entire text is a URL fragment, return empty
        if self._is_url_fragment(original_text):
            return ""

        # Otherwise, return the original text (it might be a valid name)
        return original_text


def clean_byline(byline: str, return_json: bool = False) -> str | dict:
    """
    Convenience function to clean a single byline.

    Args:
        byline: Raw byline string
        return_json: If True, return structured JSON

    Returns:
        Cleaned byline string or JSON structure
    """
    cleaner = BylineCleaner()
    return cleaner.clean_byline(byline, return_json)


# Example usage and testing
if __name__ == "__main__":  # pragma: no cover
    # Test cases
    test_bylines = [
        "By John Smith, Staff Reporter",
        "Sarah Johnson and Mike Wilson, News Editors",
        "Staff Writer Bob Jones, bjones@newspaper.com",
        "By JANE DOE, SENIOR POLITICAL CORRESPONDENT",
        "mary williams & tom brown, sports writers",
        "Dr. Robert Chen, Medical Correspondent, with additional reporting by Lisa Park",
        "Staff",
        "By the Associated Press",
        "John O'Connor Jr., Business Editor (555) 123-4567",
        "Maria de la Cruz and James van der Berg III",
        "By Alex Thompson, alex.thompson@news.com, Twitter: @alexnews",
    ]

    cleaner = BylineCleaner()

    print("=== Byline Cleaning Test Results ===\n")

    for i, byline in enumerate(test_bylines, 1):
        print(f"Test {i}:")
        print(f"  Original: {byline}")

        # Clean as string
        cleaned_str = cleaner.clean_byline(byline, return_json=False)
        print(f"  String:   {cleaned_str}")

        # Clean as JSON
        cleaned_json = cleaner.clean_byline(byline, return_json=True)
        print(f"  JSON:     {json.dumps(cleaned_json, indent=12)}")
        print()
