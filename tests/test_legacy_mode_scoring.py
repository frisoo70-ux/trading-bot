import unittest

from legacy_mode_scoring import selected_mode_score_bonus


class LegacyModeScoringTests(unittest.TestCase):
    def test_pattern_mode_does_not_receive_early_momentum_bonus(self):
        bonus = selected_mode_score_bonus(
            "MODE_B_PATTERN", volume_ratio=5.0, body_ratio=1.0
        )
        self.assertEqual(bonus, 2.0)

    def test_early_momentum_bonus_is_kept_when_mode_e_is_selected(self):
        bonus = selected_mode_score_bonus(
            "MODE_E_EARLY_MOMENTUM", volume_ratio=3.0, body_ratio=0.75
        )
        self.assertEqual(bonus, 7.0)

    def test_candle_reversal_bonus_uses_its_own_confirmations(self):
        bonus = selected_mode_score_bonus(
            "MODE_F_CANDLE_REVERSAL",
            mode_f_score=3.5,
            mode_f_confirmation_count=4,
        )
        self.assertEqual(bonus, 5.9)

    def test_unbonused_modes_return_zero(self):
        self.assertEqual(selected_mode_score_bonus("MODE_L_LIQUIDITY_SWEEP"), 0.0)
        self.assertEqual(selected_mode_score_bonus(None), 0.0)


if __name__ == "__main__":
    unittest.main()
