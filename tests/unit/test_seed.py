"""The seeder's offline half: provenance checks and file validation.

Cold start is the thing that kills marketplaces, so seeding matters -- but the
seeder deliberately has no scraper, and every record must document where it
came from. These tests hold that line.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from whmatch.seed import load_seed_file, validate_seed_file

VALID = {
    "side": "have",
    "category": "collectibles-graded",
    "item": "Charizard VMAX",
    "user_id": 1,
    "attributes": {"condition": "Near mint"},
    "source": "posted by the member, re-listed with permission",
}


def write(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "seed.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class TestLoadSeedFile:
    def test_accepts_a_bare_array(self, tmp_path: Path) -> None:
        assert len(load_seed_file(write(tmp_path, [VALID]))) == 1

    def test_accepts_a_wrapped_object(self, tmp_path: Path) -> None:
        assert len(load_seed_file(write(tmp_path, {"listings": [VALID]}))) == 1

    def test_a_record_without_a_source_is_rejected(self, tmp_path: Path) -> None:
        """Provenance is mandatory.

        Post-hiQ the CFAA is a weaker barrier to scraping than it was, but that
        case turned on breach of contract -- so "publicly visible" is not
        "cleared to use", and the operator has to say where each record came
        from.
        """
        record = {k: v for k, v in VALID.items() if k != "source"}
        with pytest.raises(ValueError, match="source"):
            load_seed_file(write(tmp_path, [record]))

    @pytest.mark.parametrize("missing", ["side", "item", "user_id"])
    def test_missing_required_keys_are_named(self, tmp_path: Path, missing: str) -> None:
        record = {k: v for k, v in VALID.items() if k != missing}
        with pytest.raises(ValueError, match=missing):
            load_seed_file(write(tmp_path, [record]))

    def test_a_misspelled_listings_key_is_rejected(self, tmp_path: Path) -> None:
        # Defaulting to an empty list here would seed nothing and report
        # success -- the worst outcome for someone who thinks they just
        # populated their market.
        with pytest.raises(ValueError, match="no 'listings' key"):
            load_seed_file(write(tmp_path, {"listing": [VALID]}))

    def test_a_non_array_listings_value_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="JSON array"):
            load_seed_file(write(tmp_path, {"listings": {"not": "a list"}}))

    def test_an_empty_file_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="no listings"):
            load_seed_file(write(tmp_path, []))

    def test_a_non_object_record_is_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="not an object"):
            load_seed_file(write(tmp_path, ["just a string"]))

    def test_the_error_names_the_offending_record(self, tmp_path: Path) -> None:
        bad = {k: v for k, v in VALID.items() if k != "source"}
        with pytest.raises(ValueError, match="record 1"):
            load_seed_file(write(tmp_path, [VALID, bad]))


class TestValidateSeedFile:
    def test_a_clean_file_validates_without_a_database(self, tmp_path: Path) -> None:
        # The whole point of --dry-run is to answer "is my file usable?"
        # before anything is stood up.
        report = validate_seed_file(write(tmp_path, [VALID]))
        assert (report.accepted, report.rejected) == (1, 0)

    def test_an_unknown_category_is_reported_not_raised(self, tmp_path: Path) -> None:
        record = {**VALID, "category": "no-such-pack"}
        report = validate_seed_file(write(tmp_path, [record]))
        assert report.rejected == 1
        assert "unknown category" in report.errors[0]

    def test_a_default_category_fills_in(self, tmp_path: Path) -> None:
        record = {k: v for k, v in VALID.items() if k != "category"}
        report = validate_seed_file(write(tmp_path, [record]), category="collectibles-graded")
        assert report.accepted == 1

    def test_pack_validation_rules_apply(self, tmp_path: Path) -> None:
        record = {**VALID, "notes": "dm me your password"}
        report = validate_seed_file(write(tmp_path, [record]))
        assert report.rejected == 1
        assert "prohibited" in report.errors[0]

    def test_a_missing_required_attribute_is_reported(self, tmp_path: Path) -> None:
        record = {**VALID, "attributes": {}}
        report = validate_seed_file(write(tmp_path, [record]))
        assert report.rejected == 1

    def test_a_bad_side_is_reported(self, tmp_path: Path) -> None:
        record = {**VALID, "side": "sideways"}
        report = validate_seed_file(write(tmp_path, [record]))
        assert report.rejected == 1

    def test_good_and_bad_records_are_counted_separately(self, tmp_path: Path) -> None:
        bad = {**VALID, "item": "x"}
        report = validate_seed_file(write(tmp_path, [VALID, bad]))
        assert (report.accepted, report.rejected) == (1, 1)

    def test_the_bundled_example_file_is_valid(self) -> None:
        example = Path(__file__).resolve().parents[2] / "seed" / "example.json"
        report = validate_seed_file(example)
        assert report.rejected == 0, report.errors
        assert report.accepted == 4
