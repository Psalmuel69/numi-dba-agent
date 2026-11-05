from __future__ import annotations

from numi.common.models.target import DatabaseTarget, Environment


def test_a_dumped_target_validates_back():
    """Approvals store `model_dump(mode="json")` and load it back."""
    target = DatabaseTarget(
        environment=Environment.PRODUCTION, instance="s1", schema="dbo", object="Orders"
    )
    assert DatabaseTarget.from_stored(target.model_dump(mode="json")) == target
