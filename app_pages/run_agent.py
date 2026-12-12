from pathlib import Path

import streamlit as st

import retry_queue as Q
import ui_data as D
import paths

state = D.run_state()
running = state["running"]
cfg = D.load_config()
retry_busy = any(i["status"] == "running" for i in D.queue_items())

# ------------------------------------------------------------- controls
with st.container(border=True):
    queries = [e["search_query"] for e in cfg.get("search_runs", [])]
    with st.container(horizontal=True, vertical_alignment="bottom"):
        mode = st.segmented_control(
            "Mode", ["Dry", "Live", "Retry incompletes"], default="Dry", key="run_mode_pick",
            disabled=running,
            help="Dry screens postings without applying. Live submits applications. "
                 "Retry re-attempts every Incomplete row with the latest fixes.")
        query = st.selectbox("Search query", ["All enabled queries", *queries], disabled=running or mode == "Retry incompletes",
                             help="Run a single search_runs entry instead of the whole list.")
        start = st.button("Start", type="primary", icon=":material/play_arrow:",
                          disabled=running or not mode or retry_busy,
                          help="Waits for the retry in progress to finish (they share Chrome)." if retry_busy else None)
        stop = st.button("Stop", icon=":material/stop:", disabled=not running)

if start and not running and mode:
    m = {"Dry": "dry", "Live": "live", "Retry incompletes": "retry"}[mode]
    proc, run_file = D.start_run(m, None if query == "All enabled queries" else query)
    st.session_state.proc, st.session_state.run_mode, st.session_state.current_run_file = proc, m, run_file
    st.rerun()
if stop and running:
    D.stop_run(state)
    st.toast("Stop signal sent", icon=":material/stop_circle:")

# ------------------------------------------------------------ retry queue
QUEUE_LABEL = {"queued": "Waiting", "running": "Running now", "applied": "Applied", "incomplete": "Still blocked",
               "failed": "Failed", "canceled": "Canceled"}


@st.fragment(run_every=2)
def retry_queue_view() -> None:
    items = D.queue_items()
    if not items:
        return
    active = [i for i in items if i["status"] in ("queued", "running")]
    with st.container(border=True):
        with st.container(horizontal=True, vertical_alignment="center"):
            st.markdown(f"**:material/queue: Retry queue** · {len(active)} to go · runs one at a time")
            st.space("stretch")
            if any(i["status"] == "queued" for i in items):
                if st.button("Cancel waiting", icon=":material/block:", key="q_cancel_all"):
                    Q.cancel_all_queued()
                    st.rerun()
            if any(i["status"] not in ("queued", "running") for i in items):
                if st.button("Clear finished", icon=":material/clear_all:", key="q_clear"):
                    Q.clear_finished()
                    st.rerun()
        rows = ([i for i in items if i["status"] == "running"] + [i for i in items if i["status"] == "queued"]
                + [i for i in reversed(items) if i["status"] not in ("queued", "running")])
        for it in rows:
            with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                icon = {"queued": ":material/schedule:", "running": ":material/sync:", "applied": ":material/check_circle:",
                        "incomplete": ":material/error:", "failed": ":material/cancel:", "canceled": ":material/block:"}[it["status"]]
                when = (D.format_elapsed(it["started_at"], it.get("ended_at")) if it.get("started_at") else "")
                txt = f"{icon} **#{it['tracker_id']} {it.get('company', '')}** · {QUEUE_LABEL[it['status']]}"
                if when:
                    txt += f" · {when}"
                if it.get("wait_for_you"):
                    txt += " · waits for you"
                st.markdown(txt, width="content")
                if it.get("result") and it["status"] not in ("queued", "running"):
                    what, _task = D.explain(it["result"]) if it["status"] in ("applied", "incomplete") else (it["result"], "")
                    st.caption(what, width="content")
                st.space("stretch")
                if it["status"] in ("queued", "running"):
                    if st.button("Stop" if it["status"] == "running" else "Cancel", key=f"q_cancel_{it['qid']}",
                                 icon=":material/stop:" if it["status"] == "running" else ":material/close:",
                                 type="tertiary"):
                        Q.cancel(it["qid"])
                        st.rerun()
            if it["status"] == "running" and it.get("log"):
                with st.expander("Live log", icon=":material/terminal:", expanded=True):
                    st.code(D.read_text_tail(D.Path(it["log"]), 2500) or "(starting…)", language="text", wrap_lines=True)


retry_queue_view()

# ------------------------------------------------------------ run view
runs = D.list_run_files()
if not runs:
    st.info("No runs yet. Pick a mode and press **Start**.", icon=":material/info:")
    st.stop()

current = state["run_file"] if running else st.session_state.get("current_run_file")
labels = {p: p.stem.replace("T", " ") for p in runs}
default_idx = runs.index(Path(current)) if current and Path(current) in runs else 0
picked = st.selectbox("Run", runs, index=default_idx, format_func=lambda p: labels[p],
                      help="The newest run is selected by default; pick an older one to review it.")
live_view = running and current and Path(current) == picked


@st.fragment(run_every=2 if live_view else None)
def run_view(run_file: Path) -> None:
    summary = D.run_summary(D.read_run_events(run_file))
    meta, end = summary["meta"], summary["end"]
    state_label = "Running" if live_view else ("Done" if end else "Interrupted")
    with st.container(horizontal=True):
        st.metric("State", state_label, border=True)
        st.metric("Mode", (meta.get("mode") or "-").title(), border=True)
        st.metric("Evaluated", summary["total"], border=True)
        st.metric("Applied", summary["applied"], border=True)
        st.metric("Incomplete", len(summary["incompletes"]), border=True)
        st.metric("Skipped", summary["skipped"], border=True)
        st.metric("Elapsed", D.format_elapsed(meta.get("started_at", ""), end.get("ended_at") if end else None), border=True)

    left, right = st.columns([3, 2], gap="medium")
    with left:
        st.markdown("**Postings evaluated**")
        st.dataframe(
            D.decisions_df(summary["decisions"]), hide_index=True, height=480,
            column_config={
                "Fit": st.column_config.ProgressColumn("Fit", min_value=0, max_value=100, format="%d%%", width="small"),
                "Role": st.column_config.TextColumn("Role", width=240),
                "Link": st.column_config.LinkColumn("Link", display_text=":material/open_in_new:", width="small"),
            },
            alt="Postings evaluated in this run with fit score and result",
        )
    with right:
        st.markdown("**Log**")
        log = D.read_text_tail(run_file.with_suffix(".log"), 60_000)
        with st.container(height=480, border=True):
            st.code(log or "(empty)", language="text", wrap_lines=True)

    incs = summary["incompletes"]
    if incs:
        st.markdown(f"**Incompletes in this run** · {len(incs)} · select one to see where it stopped")
        idf = D.pd.DataFrame([{
            "Company": d.get("company", "-"),
            "What happened": D.explain((d.get("apply_artifacts") or {}).get("status", ""))[0],
            "Your next step": D.explain((d.get("apply_artifacts") or {}).get("status", ""))[1],
            "Final page": (d.get("apply_artifacts") or {}).get("final_url") or "",
        } for d in incs])
        ev = st.dataframe(idf, hide_index=True, on_select="rerun", selection_mode="single-row",
                          key=f"incs_{run_file.stem}",
                          column_config={"What happened": st.column_config.TextColumn(width=240),
                                         "Your next step": st.column_config.TextColumn(width=240),
                                         "Final page": st.column_config.LinkColumn(display_text=":material/open_in_new:")},
                          alt="Applications in this run that did not submit")
        if ev.selection.rows:
            art = incs[ev.selection.rows[0]].get("apply_artifacts") or {}
            png = art.get("screenshot_path")
            if png and paths.data_path(png).exists():
                st.image(str(paths.data_path(png)), alt="Screenshot of the page where this application stopped")
            if art.get("traceback"):
                st.code(art["traceback"], language="text")


run_view(picked)
