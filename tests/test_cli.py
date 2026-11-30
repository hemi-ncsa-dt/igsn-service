"""Backfill logic.

``seed_counters`` is the one step in the migration that can cause a duplicate
IGSN, so it gets the most attention here.
"""

import httpx
import pytest
import respx
from click.testing import CliRunner
from conftest import TEST_DB_NAME, TEST_MONGO_URI

from app import cli
from app import db as db_module
from app.cli import parse_igsn
from app.config import get_settings
from app.services.vocab import get_vocabularies, validate_prefix


class TestParseIgsn:
    @pytest.mark.parametrize(
        "igsn,expected",
        [
            ("JHAMAA00001", ("JHAMAA", 1, None)),
            ("JHAMAA00042", ("JHAMAA", 42, None)),
            ("JHAMAA99999", ("JHAMAA", 99999, None)),
            ("JHAMAA00001-001", ("JHAMAA", 1, "JHAMAA00001")),
            ("JHAMAA00001-001-002", ("JHAMAA", 1, "JHAMAA00001-001")),
            ("JHAMAA00001-S1R0C0", ("JHAMAA", 1, "JHAMAA00001")),
        ],
    )
    def test_valid(self, igsn, expected):
        assert parse_igsn(igsn) == expected

    def test_lowercase_is_accepted(self):
        assert parse_igsn("jhamaa00001") == ("JHAMAA", 1, None)

    @pytest.mark.parametrize(
        "igsn", ["", "JHAMAA", "JHAMAA0001", "JHAM00001", "JH-AMAA00001", "not an igsn"]
    )
    def test_malformed(self, igsn):
        assert parse_igsn(igsn) is None

    def test_childs_sequence_is_its_parents(self):
        """A child's digits are its parent's sequence, not a new one.

        Reading 003 out of JHAMAA00007-003 as a top-level sequence would be
        harmless here but catastrophic in _highest_top_level.
        """
        assert parse_igsn("JHAMAA00007-003") == ("JHAMAA", 7, "JHAMAA00007")


class TestSeedCounters:
    async def test_raises_counters_to_observed_high_water_mark(self, database):
        await database["records"].insert_many(
            [
                {"igsn": "JHAMAA00001", "doi": "10.1/a", "prefix": "JHAMAA"},
                {"igsn": "JHAMAA00007", "doi": "10.1/b", "prefix": "JHAMAA"},
                {"igsn": "NWXCRA00003", "doi": "10.1/c", "prefix": "NWXCRA"},
            ]
        )
        rows = await cli.seed_counters(db=database)
        assert {r["prefix"]: r["to"] for r in rows} == {"JHAMAA": 7, "NWXCRA": 3}
        assert (await database["counters"].find_one({"_id": "JHAMAA"}))["seq"] == 7
        assert (await database["counters"].find_one({"_id": "NWXCRA"}))["seq"] == 3

    async def test_children_do_not_inflate_the_counter(self, database):
        """A child suffix must never be read as a top-level sequence."""
        await database["records"].insert_many(
            [
                {"igsn": "JHAMAA00002", "doi": "10.1/a", "prefix": "JHAMAA"},
                {"igsn": "JHAMAA00002-001", "doi": "10.1/b", "prefix": "JHAMAA"},
                {"igsn": "JHAMAA00002-999", "doi": "10.1/c", "prefix": "JHAMAA"},
                {"igsn": "JHAMAA00002-001-005", "doi": "10.1/d", "prefix": "JHAMAA"},
            ]
        )
        await cli.seed_counters(db=database)
        assert (await database["counters"].find_one({"_id": "JHAMAA"}))["seq"] == 2

    async def test_never_lowers_a_counter(self, database):
        """Lowering a counter is how you re-issue an existing identifier."""
        await database["counters"].insert_one({"_id": "JHAMAA", "seq": 500})
        await database["records"].insert_one(
            {"igsn": "JHAMAA00003", "doi": "10.1/a", "prefix": "JHAMAA"}
        )
        rows = await cli.seed_counters(db=database)
        assert rows[0]["raised"] is False
        assert (await database["counters"].find_one({"_id": "JHAMAA"}))["seq"] == 500

    async def test_dry_run_writes_nothing(self, database):
        await database["records"].insert_one(
            {"igsn": "JHAMAA00009", "doi": "10.1/a", "prefix": "JHAMAA"}
        )
        rows = await cli.seed_counters(db=database, dry_run=True)
        assert rows == [{"prefix": "JHAMAA", "from": 0, "to": 9, "raised": True}]
        assert await database["counters"].count_documents({}) == 0

    async def test_explicit_marks_let_operator_take_cross_instance_max(self, database):
        """The marks from every instance must be merged before any are written."""
        await cli.seed_counters(observed={"JHAMAA": 120, "NWXCRA": 44}, db=database)
        assert (await database["counters"].find_one({"_id": "JHAMAA"}))["seq"] == 120
        assert (await database["counters"].find_one({"_id": "NWXCRA"}))["seq"] == 44

    async def test_malformed_igsns_are_ignored(self, database):
        await database["records"].insert_many(
            [
                {"igsn": "JHAMAA00004", "doi": "10.1/a", "prefix": "JHAMAA"},
                {"igsn": "GARBAGE", "doi": "10.1/b"},
            ]
        )
        rows = await cli.seed_counters(db=database)
        assert rows == [{"prefix": "JHAMAA", "from": 0, "to": 4, "raised": True}]

    async def test_seeded_counter_prevents_duplicate_allocation(self, database, tenant):
        """The end-to-end point of the whole exercise.

        After a backfill, the next allocation must continue past the imported
        records rather than colliding with them.
        """
        from app.services import allocator

        await database["records"].insert_one(
            {
                "igsn": "JHAMAA00042",
                "doi": "10.83961/jhamaa00042",
                "prefix": "JHAMAA",
                "tenant": tenant["slug"],
                "status": "findable",
            }
        )
        await cli.seed_counters(db=database)
        docs = await allocator.allocate("JHAMAA", 1, tenant, db=database)
        assert docs[0]["igsn"] == "JHAMAA00043"


class TestVerify:
    async def test_reports_ok(self, database):
        await database["records"].insert_one(
            {"igsn": "JHAMAA00003", "doi": "10.1/a", "prefix": "JHAMAA",
             "status": "reserved"}
        )
        await database["counters"].insert_one({"_id": "JHAMAA", "seq": 3})
        result = await cli.verify(db=database)
        assert result["behind"] == []
        assert result["prefixes"] == [
            {
                "prefix": "JHAMAA",
                "seq": 3,
                "highest_record": 3,
                "records": 1,
                "behind": False,
            }
        ]

    async def test_flags_a_counter_behind_reality(self, database):
        """This is the pre-flight check before switching an instance over."""
        await database["records"].insert_one(
            {"igsn": "JHAMAA00009", "doi": "10.1/a", "prefix": "JHAMAA",
             "status": "reserved"}
        )
        await database["counters"].insert_one({"_id": "JHAMAA", "seq": 2})
        result = await cli.verify(db=database)
        assert result["behind"] == ["JHAMAA"]

    async def test_reports_status_breakdown(self, database):
        await database["records"].insert_many(
            [
                {"igsn": "JHAMAA00001", "doi": "10.1/a", "prefix": "JHAMAA",
                 "status": "findable"},
                {"igsn": "JHAMAA00002", "doi": "10.1/b", "prefix": "JHAMAA",
                 "status": "reserved"},
            ]
        )
        await database["counters"].insert_one({"_id": "JHAMAA", "seq": 2})
        result = await cli.verify(db=database)
        assert result["by_status"] == {"findable": 1, "reserved": 1}


class TestCreateTenant:
    async def test_creates_and_returns_token_once(self, database):
        token = await cli.create_tenant(
            slug="htmdec-girder",
            name="HTMDEC Girder",
            doi_prefix="10.82581",
            repository_id="jhu.hemi-igsn",
            password_env="DATACITE_PW_HTMDEC",
            institutions=["JH"],
            landing_template="https://data.htmdec.org/#igsn/{igsn}",
            db=database,
        )
        assert token
        stored = await database["tenants"].find_one({"slug": "htmdec-girder"})
        assert stored["allowed_institutions"] == ["JH"]
        assert stored["landing_template"] == "https://data.htmdec.org/#igsn/{igsn}"
        assert stored["datacite"]["doi_prefix"] == "10.82581"
        # Only the hash is persisted.
        assert "token" not in stored
        assert stored["token_sha256"] != token

    async def test_duplicate_slug_is_rejected(self, database, tenant):
        with pytest.raises(ValueError, match="already exists"):
            await cli.create_tenant(
                slug=tenant["slug"],
                name="dup",
                doi_prefix="10.1",
                repository_id="x",
                password_env="X",
                db=database,
            )


class FakeGirderClient:
    """Stands in for girder_client.GirderClient over the /deposition endpoints."""

    urlBase = "https://data.htmdec.org/api/v1"

    def __init__(self, depositions):
        self._depositions = depositions

    def get(self, path, parameters=None):
        if path == "deposition":
            offset = (parameters or {}).get("offset", 0)
            limit = (parameters or {}).get("limit", 500)
            # Mimic Girder: the list view omits ACLed relatedIdentifiers.
            page = self._depositions[offset : offset + limit]
            return [
                {k: v for k, v in d.items() if k != "metadata"}
                | {"metadata": {k: v for k, v in d["metadata"].items()
                                if k != "relatedIdentifiers"}}
                for d in page
            ]
        if path.startswith("deposition/"):
            wanted = path.split("/", 1)[1]
            return next(d for d in self._depositions if str(d["_id"]) == wanted)
        raise AssertionError(f"unexpected path {path}")


def _deposition(igsn, _id, **metadata):
    return {
        "_id": _id,
        "igsn": igsn,
        "state": "draft",  # Girder never advances this
        "created": "2025-01-01T00:00:00+00:00",
        "metadata": {
            "titles": [{"title": f"Sample {igsn}"}],
            "relatedIdentifiers": [
                {
                    "relationType": "IsPartOf",
                    "relatedIdentifier": "JHAMAA00001",
                    "relatedIdentifierType": "IGSN",
                }
            ],
            **metadata,
        },
    }


class TestImportGirder:
    @pytest.fixture
    async def girder(self):
        return FakeGirderClient(
            [
                _deposition("JHAMAA00001", "aaa"),
                _deposition("JHAMAA00001-001", "bbb"),
                _deposition("JHAMAA00005", "ccc"),
                _deposition("NOTANIGSN", "ddd"),
            ]
        )

    async def test_imports_records(self, database, tenant, girder):
        result = await cli.import_girder(
            girder_client=girder, tenant_slug=tenant["slug"], db=database
        )
        assert result["imported"] == 3
        assert result["malformed"] == 1
        assert await database["records"].count_documents({}) == 3

    async def test_reports_high_water_marks_excluding_children(
        self, database, tenant, girder
    ):
        result = await cli.import_girder(
            girder_client=girder, tenant_slug=tenant["slug"], db=database
        )
        assert result["observed"] == {"JHAMAA": 5}

    async def test_derives_parent_and_doi(self, database, tenant, girder):
        await cli.import_girder(
            girder_client=girder, tenant_slug=tenant["slug"], db=database
        )
        child = await database["records"].find_one({"igsn": "JHAMAA00001-001"})
        assert child["parent_igsn"] == "JHAMAA00001"
        assert child["doi"] == "10.83961/jhamaa00001-001"
        assert child["prefix"] == "JHAMAA"

    async def test_fetches_full_record_for_related_identifiers(
        self, database, tenant, girder
    ):
        """The list endpoint hides them; a metadata copy missing them is wrong."""
        await cli.import_girder(
            girder_client=girder, tenant_slug=tenant["slug"], db=database
        )
        record = await database["records"].find_one({"igsn": "JHAMAA00001"})
        assert record["metadata"]["relatedIdentifiers"]

    async def test_everything_arrives_reserved(self, database, tenant, girder):
        """Girder's state is meaningless; sync_status establishes the truth."""
        await cli.import_girder(
            girder_client=girder, tenant_slug=tenant["slug"], db=database
        )
        statuses = {
            doc["status"] async for doc in database["records"].find({}, {"status": 1})
        }
        assert statuses == {"reserved"}

    async def test_landing_template_is_applied(self, database, tenant, girder):
        await cli.import_girder(
            girder_client=girder,
            tenant_slug=tenant["slug"],
            landing_template="https://data.htmdec.org/#igsn/{igsn}",
            db=database,
        )
        record = await database["records"].find_one({"igsn": "JHAMAA00005"})
        assert record["landing_page"] == "https://data.htmdec.org/#igsn/JHAMAA00005"

    async def test_records_the_girder_backpointer(self, database, tenant, girder):
        await cli.import_girder(
            girder_client=girder, tenant_slug=tenant["slug"], db=database
        )
        record = await database["records"].find_one({"igsn": "JHAMAA00005"})
        assert record["external_ref"] == {
            "system": "girder",
            "instance": "https://data.htmdec.org/api/v1",
            "id": "ccc",
        }

    async def test_rerun_is_idempotent(self, database, tenant, girder):
        await cli.import_girder(
            girder_client=girder, tenant_slug=tenant["slug"], db=database
        )
        again = await cli.import_girder(
            girder_client=girder, tenant_slug=tenant["slug"], db=database
        )
        assert again["imported"] == 0
        assert again["skipped"] == 3
        assert await database["records"].count_documents({}) == 3

    async def test_dry_run_writes_nothing(self, database, tenant, girder):
        result = await cli.import_girder(
            girder_client=girder, tenant_slug=tenant["slug"], dry_run=True, db=database
        )
        assert result["imported"] == 3
        assert await database["records"].count_documents({}) == 0

    async def test_pagination(self, database, tenant):
        girder = FakeGirderClient(
            [_deposition(f"JHAMAA{n:05d}", f"id{n}") for n in range(1, 26)]
        )
        result = await cli.import_girder(
            girder_client=girder, tenant_slug=tenant["slug"], page_size=10, db=database
        )
        assert result["imported"] == 25
        assert result["observed"] == {"JHAMAA": 25}

    async def test_unknown_tenant_is_rejected(self, database, girder):
        with pytest.raises(ValueError, match="No tenant"):
            await cli.import_girder(
                girder_client=girder, tenant_slug="nope", db=database
            )


class TestSyncStatus:
    @pytest.fixture
    async def imported(self, database, tenant):
        await database["records"].insert_many(
            [
                {
                    "igsn": "JHAMAA00001",
                    "doi": "10.83961/jhamaa00001",
                    "prefix": "JHAMAA",
                    "tenant": tenant["slug"],
                    "status": "reserved",
                    "created": None,
                },
                {
                    "igsn": "JHAMAA00002",
                    "doi": "10.83961/jhamaa00002",
                    "prefix": "JHAMAA",
                    "tenant": tenant["slug"],
                    "status": "reserved",
                    "created": None,
                },
            ]
        )

    @respx.mock
    async def test_published_dois_are_detected(self, database, tenant, imported):
        """Girder says draft; DataCite says findable. DataCite wins."""
        respx.get("https://api.test.datacite.org/dois/10.83961/jhamaa00001").mock(
            return_value=httpx.Response(
                200, json={"data": {"attributes": {"state": "findable"}}}
            )
        )
        respx.get("https://api.test.datacite.org/dois/10.83961/jhamaa00002").mock(
            return_value=httpx.Response(404, json={})
        )

        result = await cli.sync_status(tenant_slug=tenant["slug"], db=database)
        assert result == {"published": 1, "unpublished": 1, "errors": 0}

        first = await database["records"].find_one({"igsn": "JHAMAA00001"})
        assert first["status"] == "findable"
        second = await database["records"].find_one({"igsn": "JHAMAA00002"})
        assert second["status"] == "reserved"

    @respx.mock
    async def test_registered_state_is_mapped(self, database, tenant, imported):
        respx.get(url__startswith="https://api.test.datacite.org/dois/").mock(
            return_value=httpx.Response(
                200, json={"data": {"attributes": {"state": "registered"}}}
            )
        )
        await cli.sync_status(tenant_slug=tenant["slug"], db=database)
        record = await database["records"].find_one({"igsn": "JHAMAA00001"})
        assert record["status"] == "registered"

    @respx.mock
    async def test_datacite_draft_stays_reserved(self, database, tenant, imported):
        """A DataCite draft was never really published; don't claim it was."""
        respx.get(url__startswith="https://api.test.datacite.org/dois/").mock(
            return_value=httpx.Response(
                200, json={"data": {"attributes": {"state": "draft"}}}
            )
        )
        result = await cli.sync_status(tenant_slug=tenant["slug"], db=database)
        assert result["published"] == 0
        record = await database["records"].find_one({"igsn": "JHAMAA00001"})
        assert record["status"] == "reserved"

    @respx.mock
    async def test_lookup_errors_are_counted_not_fatal(self, database, tenant, imported):
        respx.get(url__startswith="https://api.test.datacite.org/dois/").mock(
            return_value=httpx.Response(503, text="down")
        )
        result = await cli.sync_status(tenant_slug=tenant["slug"], db=database)
        assert result["errors"] == 2
        record = await database["records"].find_one({"igsn": "JHAMAA00001"})
        assert record["status"] == "reserved"

    @respx.mock
    async def test_dry_run_writes_nothing(self, database, tenant, imported):
        respx.get(url__startswith="https://api.test.datacite.org/dois/").mock(
            return_value=httpx.Response(
                200, json={"data": {"attributes": {"state": "findable"}}}
            )
        )
        await cli.sync_status(tenant_slug=tenant["slug"], dry_run=True, db=database)
        record = await database["records"].find_one({"igsn": "JHAMAA00001"})
        assert record["status"] == "reserved"


class TestFixLandingPages:
    """Repairing records that already carry a URL DataCite will not accept."""

    async def test_clears_a_bare_fragment(self, database, tenant):
        await database["records"].insert_one(
            {
                "igsn": "JHBBMX00001",
                "doi": "10.83961/jhbbmx00001",
                "prefix": "JHBBMX",
                "tenant": tenant["slug"],
                "status": "reserved",
                "landing_page": "#igsn/JHBBMX00001",
                "metadata": {"url": "#igsn/JHBBMX00001"},
            }
        )
        result = await cli.fix_landing_pages(db=database)
        assert result["cleared"] == 1

        record = await database["records"].find_one({"igsn": "JHBBMX00001"})
        # Cleared, not patched to a guess: the service's own resolver takes over,
        # which is the designed default and always valid.
        assert record["landing_page"] is None
        assert "url" not in record["metadata"]

    async def test_leaves_valid_landing_pages_alone(self, database, tenant):
        await database["records"].insert_one(
            {
                "igsn": "JHBBMX00002",
                "doi": "10.83961/jhbbmx00002",
                "prefix": "JHBBMX",
                "tenant": tenant["slug"],
                "status": "reserved",
                "landing_page": "https://data.htmdec.org/#igsn/JHBBMX00002",
            }
        )
        result = await cli.fix_landing_pages(db=database)
        assert result == {
            "cleared": 0,
            "kept": 1,
            "skipped_published": 0,
            "examples": [],
        }

    async def test_will_not_touch_a_published_record(self, database, tenant):
        """Its URL is registered at DataCite; changing it is a deliberate act."""
        await database["records"].insert_one(
            {
                "igsn": "JHBBMX00003",
                "doi": "10.83961/jhbbmx00003",
                "prefix": "JHBBMX",
                "tenant": tenant["slug"],
                "status": "findable",
                "landing_page": "#igsn/JHBBMX00003",
            }
        )
        result = await cli.fix_landing_pages(db=database)
        assert result["skipped_published"] == 1
        assert result["cleared"] == 0
        record = await database["records"].find_one({"igsn": "JHBBMX00003"})
        assert record["landing_page"] == "#igsn/JHBBMX00003"

    async def test_dry_run_writes_nothing(self, database, tenant):
        await database["records"].insert_one(
            {
                "igsn": "JHBBMX00004",
                "doi": "10.83961/jhbbmx00004",
                "prefix": "JHBBMX",
                "tenant": tenant["slug"],
                "status": "reserved",
                "landing_page": "#igsn/JHBBMX00004",
            }
        )
        result = await cli.fix_landing_pages(db=database, dry_run=True)
        assert result["cleared"] == 1
        assert result["examples"] == ["JHBBMX00004: '#igsn/JHBBMX00004'"]
        record = await database["records"].find_one({"igsn": "JHBBMX00004"})
        assert record["landing_page"] == "#igsn/JHBBMX00004"

    async def test_can_be_scoped_to_one_tenant(self, database, tenant, other_tenant):
        for slug, igsn in ((tenant["slug"], "JHBBMX00005"), (other_tenant["slug"], "TMAMAA00001")):
            await database["records"].insert_one(
                {
                    "igsn": igsn,
                    "doi": f"10.1/{igsn.lower()}",
                    "prefix": igsn[:6],
                    "tenant": slug,
                    "status": "reserved",
                    "landing_page": f"#igsn/{igsn}",
                }
            )
        result = await cli.fix_landing_pages(tenant_slug=tenant["slug"], db=database)
        assert result["cleared"] == 1
        untouched = await database["records"].find_one({"igsn": "TMAMAA00001"})
        assert untouched["landing_page"] == "#igsn/TMAMAA00001"

    async def test_repaired_record_then_publishes(self, database, tenant, metadata):
        """End to end: repair, then the preflight no longer objects."""
        import httpx
        import respx

        from app.services import allocator, publisher

        docs = await allocator.allocate("JHAMAA", 1, tenant, metadata=metadata)
        igsn = docs[0]["igsn"]
        await database["records"].update_one(
            {"igsn": igsn}, {"$set": {"landing_page": f"#igsn/{igsn}"}}
        )

        await publisher.enqueue(igsn, tenant, "findable")
        await publisher.drain_once(database)
        assert (await database["records"].find_one({"igsn": igsn}))["status"] == "failed"

        await cli.fix_landing_pages(db=database)
        with respx.mock:
            respx.post("https://api.test.datacite.org/dois").mock(
                return_value=httpx.Response(201, json={})
            )
            await publisher.enqueue(igsn, tenant, "findable")
            await publisher.drain_once(database)

        record = await database["records"].find_one({"igsn": igsn})
        assert record["status"] == "findable"
        # And the resolver URL is what got registered.
        assert record["datacite"]["last_request"]["url"] == (
            f"https://igsn.example.org/{igsn}"
        )


class TestListInstitutions:
    async def test_lists_vocabulary_and_tenant_scope(self, database, tenant):
        result = await cli.list_institutions(tenant_slug=tenant["slug"], db=database)
        assert "JH" in result["institutions"]
        assert result["allowed"] == ["JH", "NW"]

    async def test_without_tenant_allowed_is_none(self, database):
        result = await cli.list_institutions(db=database)
        assert result["allowed"] is None

    async def test_unknown_tenant_is_rejected(self, database):
        with pytest.raises(ValueError, match="No tenant"):
            await cli.list_institutions(tenant_slug="nope", db=database)


class TestAddInstitution:
    async def test_adds_with_default_lab(self, database):
        before = await get_vocabularies(database)
        result = await cli.add_institution(
            code="sc", name="University of Southern California", db=database
        )
        assert result == {
            "created": True, "added_labs": ["X"], "version": before["version"] + 1
        }
        vocab = await get_vocabularies(database)
        assert vocab["institutions"]["SC"] == {
            "code": "SC", "name": "University of Southern California", "labs": {"X": "Other"}
        }
        # Materials survive the rewrite.
        assert vocab["materials"] == before["materials"]
        assert validate_prefix("SCXMAL", vocab) == "SCXMAL"

    async def test_adds_labs_to_existing(self, database):
        result = await cli.add_institution(
            code="NW", name="Northwestern University", labs={"a": "Some Lab"},
            db=database,
        )
        assert result["created"] is False
        assert result["added_labs"] == ["A"]
        vocab = await get_vocabularies(database)
        assert vocab["institutions"]["NW"]["labs"] == {"X": "Other", "A": "Some Lab"}

    async def test_rerun_is_a_noop(self, database):
        before = await get_vocabularies(database)
        result = await cli.add_institution(
            code="NW", name="Northwestern University", db=database
        )
        assert result["added_labs"] == []
        assert (await get_vocabularies(database))["version"] == before["version"]

    async def test_refuses_to_rename_institution(self, database):
        with pytest.raises(ValueError, match="refusing to rename"):
            await cli.add_institution(code="NW", name="Northwest U", db=database)

    async def test_refuses_to_rename_lab(self, database):
        with pytest.raises(ValueError, match="refusing to rename"):
            await cli.add_institution(
                code="NW", name="Northwestern University", labs={"X": "Misc"},
                db=database,
            )

    @pytest.mark.parametrize("code,labs", [("S", None), ("SC1", None), ("SC", {"AB": "x"})])
    async def test_rejects_malformed_codes(self, database, code, labs):
        with pytest.raises(ValueError, match="must be"):
            await cli.add_institution(code=code, name="n", labs=labs, db=database)


class TestAllowInstitutions:
    async def test_adds_code(self, database, tenant):
        result = await cli.allow_institutions(
            tenant_slug=tenant["slug"], codes=["tm", "JH"], db=database
        )
        assert result == {"added": ["TM"], "allowed": ["JH", "NW", "TM"]}
        stored = await database["tenants"].find_one({"slug": tenant["slug"]})
        assert stored["allowed_institutions"] == ["JH", "NW", "TM"]

    async def test_unknown_code_is_rejected(self, database, tenant):
        with pytest.raises(ValueError, match="Not in the vocabulary: ZZ"):
            await cli.allow_institutions(
                tenant_slug=tenant["slug"], codes=["ZZ"], db=database
            )

    async def test_unknown_tenant_is_rejected(self, database):
        with pytest.raises(ValueError, match="No tenant"):
            await cli.allow_institutions(tenant_slug="nope", codes=["JH"], db=database)

    async def test_unrestricted_tenant_needs_restrict(self, database, tenant):
        """An empty list means any institution; adding one narrows it."""
        await database["tenants"].update_one(
            {"slug": tenant["slug"]}, {"$set": {"allowed_institutions": []}}
        )
        with pytest.raises(ValueError, match="--restrict"):
            await cli.allow_institutions(
                tenant_slug=tenant["slug"], codes=["JH"], db=database
            )
        result = await cli.allow_institutions(
            tenant_slug=tenant["slug"], codes=["JH"], restrict=True, db=database
        )
        assert result["allowed"] == ["JH"]


class TestInstitutionCommands:
    """The click shell: option parsing and output, against the real database."""

    @pytest.fixture
    def run(self, monkeypatch, database):
        # Each command runs its own event loop via asyncio.run, so it needs its
        # own client rather than the fixture's; point the real connect() at the
        # test database.
        monkeypatch.setenv("IGSN_MONGO_URI", TEST_MONGO_URI)
        monkeypatch.setenv("IGSN_MONGO_DB", TEST_DB_NAME)
        get_settings.cache_clear()
        yield lambda *args: CliRunner().invoke(cli.cli, list(args))
        get_settings.cache_clear()
        db_module.set_db(database)

    def test_add_then_allow_then_list(self, run, tenant):
        out = run("add-institution", "--code", "SC",
                  "--name", "University of Southern California",
                  "--lab", "A=Some Lab", "--lab", "X=Other")
        assert out.exit_code == 0, out.output
        assert "Added SC with labs A, X" in out.output

        out = run("allow-institution", "--tenant", tenant["slug"], "--code", "SC")
        assert out.exit_code == 0, out.output
        assert "Tenant now allows: JH, NW, SC" in out.output

        out = run("list-institutions", "--tenant", tenant["slug"])
        assert out.exit_code == 0, out.output
        assert "* SC  University of Southern California  [A=Some Lab, X=Other]" in out.output
        assert "  TM  " in out.output

    def test_bad_lab_syntax(self, run):
        out = run("add-institution", "--code", "SC", "--name", "x", "--lab", "A")
        assert out.exit_code != 0
        assert "expected CODE=Label" in out.output

    def test_errors_are_reported_not_raised(self, run, tenant):
        out = run("allow-institution", "--tenant", tenant["slug"], "--code", "ZZ")
        assert out.exit_code == 1
        assert "Not in the vocabulary: ZZ" in out.output
