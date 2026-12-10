"""Statistical helper tests."""

from __future__ import annotations

import pytest

from valuestream.algorithms.stats import contingency_tests, proportions_ztest, variant_comparison


@pytest.mark.unit
def test_variant_comparison_returns_lift_and_two_proportion_z_test() -> None:
    result = variant_comparison(
        test_positives=30,
        test_negatives=70,
        control_positives=20,
        control_negatives=80,
    )

    assert result["TestCTR"] == pytest.approx(0.3)
    assert result["ControlCTR"] == pytest.approx(0.2)
    assert result["TestSampleSize"] == 100
    assert result["ControlSampleSize"] == 100
    assert result["AbsoluteRateDifference"] == pytest.approx(0.1)
    assert result["AbsoluteRateDifference_CI_Low"] == pytest.approx(-0.0698803)
    assert result["AbsoluteRateDifference_CI_High"] == pytest.approx(0.2624816)
    assert result["Lift"] == pytest.approx(0.5)
    assert result["Lift_CI_Low"] == pytest.approx(-0.0840392)
    assert result["Lift_CI_High"] == pytest.approx(1.4564369)
    assert result["CTR"] == pytest.approx(0.25)
    assert result["Lift_Z_Score"] == pytest.approx(1.632993, rel=1e-5)
    assert result["Lift_P_Val"] == pytest.approx(0.10247, rel=1e-4)


@pytest.mark.unit
def test_variant_comparison_lift_interval_uses_configured_confidence_level() -> None:
    result = variant_comparison(
        test_positives=30,
        test_negatives=70,
        control_positives=20,
        control_negatives=80,
        confidence_level=0.8,
    )

    assert result["Lift_CI_Low"] == pytest.approx(0.0864857)
    assert result["Lift_CI_High"] == pytest.approx(1.0708970)


@pytest.mark.unit
def test_variant_comparison_lift_interval_is_display_safe_without_control_rate() -> None:
    result = variant_comparison(
        test_positives=30,
        test_negatives=70,
        control_positives=0,
        control_negatives=100,
    )

    assert result["Lift"] == 0.0
    assert result["Lift_CI_Low"] == 0.0
    assert result["Lift_CI_High"] == 0.0


@pytest.mark.unit
def test_contingency_tests_return_chi2_g_z_and_odds_ratio_outputs() -> None:
    result = contingency_tests([(30, 70), (20, 80)])

    assert result["chi2_stat"] == pytest.approx(2.666667, rel=1e-5)
    assert result["g_stat"] == pytest.approx(2.680713, rel=1e-5)
    assert result["z_score"] == pytest.approx(1.632993, rel=1e-5)
    assert result["chi2_odds_ratio_stat"] == pytest.approx(1.714286, rel=1e-5)
    low = result["g_odds_ratio_ci_low"]
    ratio = result["g_odds_ratio_stat"]
    high = result["g_odds_ratio_ci_high"]
    assert low is not None
    assert ratio is not None
    assert high is not None
    assert low < ratio < high


@pytest.mark.unit
@pytest.mark.parametrize(("test_clicks", "control_clicks", "direction"), [(0, 1, -1), (1, 0, 1)])
def test_zero_click_arm_contributes_to_all_tests(
    test_clicks: int, control_clicks: int, direction: int
) -> None:
    z = proportions_ztest(
        test_positives=test_clicks,
        test_total=100,
        control_positives=control_clicks,
        control_total=100,
    )
    assert z["z_score"] == pytest.approx(direction * (200 / 199) ** 0.5)
    assert z["z_p_val"] == pytest.approx(0.3160976220)
    table = contingency_tests(
        [(test_clicks, 100 - test_clicks), (control_clicks, 100 - control_clicks)]
    )
    assert table["chi2_p_val"] == pytest.approx(0.3160976220)
    assert table["g_p_val"] == pytest.approx(0.2381823927)
    assert table["z_p_val"] == z["z_p_val"]
    lift = variant_comparison(
        test_positives=test_clicks,
        test_negatives=100 - test_clicks,
        control_positives=control_clicks,
        control_negatives=100 - control_clicks,
    )
    assert lift["Lift_P_Val"] == z["z_p_val"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("test", "control"),
    [
        ((0, 0), (1, 99)),
        ((1, 99), (0, 0)),
        ((0, 100), (0, 50)),
        ((100, 0), (50, 0)),
    ],
)
def test_undefined_p_values_are_null(test: tuple[int, int], control: tuple[int, int]) -> None:
    table = contingency_tests([test, control])
    for key in ("z_score", "z_p_val", "chi2_p_val", "g_p_val"):
        assert table[key] is None
    z = proportions_ztest(
        test_positives=test[0],
        test_total=sum(test),
        control_positives=control[0],
        control_total=sum(control),
    )
    assert z == {"z_score": None, "z_p_val": None}
    lift = variant_comparison(
        test_positives=test[0],
        test_negatives=test[1],
        control_positives=control[0],
        control_negatives=control[1],
    )
    assert lift["Lift_P_Val"] is None
    assert lift["Lift_Z_Score"] is None


@pytest.mark.unit
def test_computed_p_values_preserve_one_and_underflowed_zero() -> None:
    equal = contingency_tests([(1, 9), (10, 90)])
    separated = contingency_tests([(0, 2000), (2000, 0)])
    for key in ("z_p_val", "chi2_p_val", "g_p_val"):
        assert equal[key] == pytest.approx(1.0)
        assert separated[key] == 0.0


@pytest.mark.unit
def test_zero_cell_arm_contributes_to_omnibus_tests_only_in_three_arm_table() -> None:
    pair = [(30, 70), (20, 80)]
    two = contingency_tests(pair)
    three = contingency_tests([*pair, (0, 100)])

    assert three["chi2_dof"] == three["g_dof"] == 2
    assert three["chi2_p_val"] != two["chi2_p_val"]
    assert three["g_p_val"] != two["g_p_val"]
    assert three["z_p_val"] is None
    assert three["chi2_odds_ratio_stat"] == two["chi2_odds_ratio_stat"]
