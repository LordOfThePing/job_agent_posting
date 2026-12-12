"""Row actions shared by every page: confirmation pop-ups and Undo.

Mark as applied / Archive always ask first and can be undone afterwards
(ui_data._edit_row snapshots the row). Retry asks when it starts more than
one application.
"""
from __future__ import annotations

import streamlit as st

import ui_data as D

ACTIONS = {
    "applied": (":material/check:", "Mark as applied",
                "Use this only after you submitted the application yourself. The agent won't touch these rows again."),
    "archive": (":material/archive:", "Archive",
                "Removes them from the to-do lists. The agent won't retry them."),
    "retry": (":material/refresh:", "Retry",
              "Adds them to the retry queue. The agent works through it one application at a time "
              "in the background (it may submit the application). The bar at the bottom shows progress."),
    "retry_wait": (":material/front_hand:", "Retry and wait for me",
                   "The agent fills everything it can. When it needs you (a PIN from your email, a CAPTCHA) "
                   "it brings that Chrome tab to the front and waits; the app shows a banner. "
                   "Finish that step in Chrome and the agent carries on."),
}


def _do(action: str, ids: list[str]) -> None:
    done = []
    for tid in ids:
        if action == "applied" and D.mark_applied(tid):
            done.append(tid)
        elif action == "archive" and D.archive_row(tid):
            done.append(tid)
    if action in ("retry", "retry_wait"):
        # Learned 2026-12-02: retries share one Chrome, so they go into a
        # queue and run one at a time (retry_queue.py); the bottom bar shows it.
        done = D.enqueue_retries(ids, wait_for_you=(action == "retry_wait"))
        skipped = [t for t in ids if t not in done]
        if done:
            st.toast(f"Queued {', '.join('#' + t for t in done)} — they run one at a time; "
                     "see the bar at the bottom.", icon=":material/queue:")
        if skipped:
            st.toast(f"Already in the queue: {', '.join('#' + t for t in skipped)}", icon=":material/info:")
    if action in ("applied", "archive") and done:
        st.session_state.last_action = {"action": action, "ids": done}


@st.dialog("Please confirm", width="medium")
def _confirm(action: str, ids: list[str], names: dict[str, str]) -> None:
    icon, label, why = ACTIONS[action]
    st.markdown(f"**{label}** · {len(ids)} application{'s' if len(ids) != 1 else ''}:")
    for tid in ids[:12]:
        st.markdown(f"- #{tid} · {names.get(tid, '')}")
    if len(ids) > 12:
        st.caption(f"…and {len(ids) - 12} more")
    st.caption(why + (" You can undo it right after." if action in ("applied", "archive") else ""))
    with st.container(horizontal=True, horizontal_alignment="right"):
        if st.button("Cancel", key="dlg_cancel"):
            st.rerun()
        if st.button(label, icon=icon, type="primary", key="dlg_ok"):
            _do(action, ids)
            st.rerun()


def request(action: str, ids: list[str], df=None) -> None:
    """Ask for confirmation (when needed), then run the action."""
    ids = [str(i) for i in ids]
    if not ids:
        return
    if action == "retry" and len(ids) == 1:
        _do(action, ids)
        return
    names = {}
    if df is not None:
        for _, r in df[df["id"].astype(str).isin(ids)].iterrows():
            names[str(r["id"])] = f"{r['company']} — {r['role']}"
    _confirm(action, ids, names)


def undo_bar() -> None:
    """After Mark as applied / Archive: a bar with an Undo button."""
    last = st.session_state.get("last_action")
    if not last:
        return
    icon, label, _ = ACTIONS[last["action"]]
    ids = last["ids"]
    with st.container(border=True, horizontal=True, vertical_alignment="center"):
        st.markdown(f"{icon} **{label}** done for {', '.join('#' + t for t in ids[:8])}"
                    + (f" and {len(ids) - 8} more" if len(ids) > 8 else ""))
        if st.button("Undo", icon=":material/undo:", type="primary", key="undo_last"):
            for tid in ids:
                D.undo_row(tid)
            st.session_state.last_action = None
            st.toast("Undone — the rows are back as they were", icon=":material/undo:")
            st.rerun()
        if st.button("Dismiss", key="undo_dismiss"):
            st.session_state.last_action = None
            st.rerun()
