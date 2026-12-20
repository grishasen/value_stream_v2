"""Stable internal field names shared by frequency-response execution paths."""

from __future__ import annotations

RANK_COLUMN = "__valuestream_frequency_rank"
ROW_ORDER_COLUMN = "__valuestream_frequency_row_order"
POSITIVE_COLUMN = "__valuestream_frequency_positive"
SEEN_CURRENT_COLUMN = "__valuestream_frequency_seen_current"
SEEN_HISTORY_COLUMN = "__valuestream_frequency_seen_history"
CONTACT_ORDER_COLUMN = "__valuestream_frequency_contact_order"
EXPOSURE_SEQUENCE_COLUMN = "__valuestream_frequency_exposure_sequence"
POSITIVE_SEQUENCE_COLUMN = "__valuestream_frequency_positive_sequence"
LAST_POSITIVE_COLUMN = "__valuestream_frequency_last_positive_sequence"
PREVIOUS_TIME_COLUMN = "__valuestream_frequency_previous_time"
STREAK_CAP = 5
SCOPE_RANK_SEQUENCE_COLUMN = "__valuestream_frequency_scope_rank_sequence"
WINDOW_START_COLUMN = "__valuestream_frequency_window_start"
BOUNDARY_TIME_COLUMN = "__valuestream_frequency_boundary_time"
BOUNDARY_SEQUENCE_COLUMN = "__valuestream_frequency_boundary_sequence"
BOUNDARY_POSITIVE_COLUMN = "__valuestream_frequency_boundary_positives"
CHECKPOINT_PARTITION_ORDER_COLUMN = "__valuestream_frequency_checkpoint_partition_order"
CHECKPOINT_LOCAL_ORDER_COLUMN = "__valuestream_frequency_checkpoint_local_order"
CHECKPOINT_SHARD_COLUMN = "__valuestream_checkpoint_shard"
DECISION_DAY_COLUMN = "__valuestream_frequency_decision_day"
PRIOR_EXPOSURES_COLUMN = "__valuestream_frequency_prior_exposures"
PRIOR_POSITIVES_COLUMN = "__valuestream_frequency_prior_positives"


__all__ = [
    "BOUNDARY_POSITIVE_COLUMN",
    "BOUNDARY_SEQUENCE_COLUMN",
    "BOUNDARY_TIME_COLUMN",
    "CHECKPOINT_LOCAL_ORDER_COLUMN",
    "CHECKPOINT_PARTITION_ORDER_COLUMN",
    "CHECKPOINT_SHARD_COLUMN",
    "CONTACT_ORDER_COLUMN",
    "DECISION_DAY_COLUMN",
    "EXPOSURE_SEQUENCE_COLUMN",
    "LAST_POSITIVE_COLUMN",
    "POSITIVE_COLUMN",
    "POSITIVE_SEQUENCE_COLUMN",
    "PREVIOUS_TIME_COLUMN",
    "PRIOR_EXPOSURES_COLUMN",
    "PRIOR_POSITIVES_COLUMN",
    "RANK_COLUMN",
    "ROW_ORDER_COLUMN",
    "SCOPE_RANK_SEQUENCE_COLUMN",
    "SEEN_CURRENT_COLUMN",
    "SEEN_HISTORY_COLUMN",
    "STREAK_CAP",
    "WINDOW_START_COLUMN",
]
