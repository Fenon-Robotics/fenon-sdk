"""Fixed values of the workstation program: motor bus, arm search and local link. Not user settings."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class WorkstationLimits:
    baud_rate: int = 1_000_000
    reply_timeout_s: float = 0.02
    read_attempts: int = 3
    board_usb_ids: frozenset[tuple[int, int]] = frozenset({(0x1A86, 0x55D3)})
    search_period_s: float = 1.0
    read_period_s: float = 0.05
    stop_timeout_s: float = 2.0
    moved_window_s: float = 1.0
    moved_ticks: int = 40
    port_users_timeout_s: float = 3.0
    link_host: str = "127.0.0.1"
    link_port: int = 47810
    page_wait_s: float = 2.5
    state_period_s: float = 1 / 15
    max_message_bytes: int = 4096
    shortest_range_ticks: int = 300
    trial_offset_ticks: int = 500
    offset_attempts: int = 3
    nudge_ticks: int = 100
    longest_save_s: float = 30.0
    can_bit_rate: int = 1_000_000
    can_silence_s: float = 0.5
    can_stall_s: float = 0.1
    can_catch_up_s: float = 0.02
    can_pose_window_s: float = 0.05
    moved_degrees: float = 3.5
    control_period_s: float = 1 / 30
    leader_max_age_s: float = 0.2
    line_up_ticks: int = 200
    still_ticks: int = 20
    furthest_lead_ticks: int = 300
    motor_ticks_per_s: int = 2000
    motor_acceleration: int = 150
    release_period_s: float = 0.1
    switch_on_pause_s: float = 0.5
    longest_round_s: float = 0.15
    reopen_at_end_s: float = 3.0
    file_part_bytes: int = 1 << 20
    longest_save_take_s: float = 10.0
    release_at_end_s: float = 1.5
    follow_ticks_per_s: float = 1800.0
    join_ticks_per_s: float = 120.0
    join_s: float = 1.5
    longest_step_s: float = 0.05
    page_word_s: float = 2.0
    take_hz: int = 30
    picture_max_age_s: float = 0.2
    picture_uses: int = 5
    sample_uses: int = 5
    late_moments: int = 5
    sample_max_age_s: float = 0.2
    camera_silence_s: float = 1.0
    camera_retry_s: float = 2.0
    camera_pause_s: float = 0.005
    camera_open_s: float = 5.0
    picture_width: int = 640
    preview_width: int = 320
    preview_period_s: float = 0.1
    longest_take_s: float = 600.0
    takes_per_project: int = 256


WORKSTATION_LIMITS = WorkstationLimits()
