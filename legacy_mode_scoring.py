"""Score bonus for the single Legacy mode selected by buy_signal."""


def selected_mode_score_bonus(
    signal_mode,
    volume_ratio=0.0,
    body_ratio=0.0,
    mode_f_score=0.0,
    mode_f_confirmation_count=0,
):
    """Return only the bonus belonging to the selected signal mode."""
    if signal_mode == "MODE_B_PATTERN":
        return 2.0
    if signal_mode == "MODE_C_CAPITULATION":
        return 2.0
    if signal_mode == "MODE_D_EMA_PULLBACK":
        return 1.5
    if signal_mode == "MODE_E_EARLY_MOMENTUM":
        return 2.5 + min(float(volume_ratio or 0.0), 5.0) + min(float(body_ratio or 0.0) * 2.0, 2.0)
    if signal_mode == "MODE_F_CANDLE_REVERSAL":
        confirmations = max(0, int(mode_f_confirmation_count or 0))
        return 1.0 + float(mode_f_score or 0.0) + min(confirmations * 0.35, 2.5)
    return 0.0
