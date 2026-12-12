from datetime import date, timedelta

import streamlit as st

import ui_actions as A
import ui_data as D

D.run_state()  # initializes retry_procs etc.
df = D.tracker_df()
if df.empty:
    st.info("No applications logged yet.", icon=":material/info:")
    st.stop()

# --------------------------------------------------------------- filters
with st.container(border=True):
    with st.container(horizontal=True, vertical_alignment="bottom"):
        outcome = st.segmented_control("Status", ["All", "Applied", "Incomplete", "Archived"], default="All",
                                       key="apps_outcome", bind="query-params")
        period = st.segmented_control("Period", ["Today", "7 days", "30 days", "All time"], default="30 days",
                                      key="apps_period", bind="query-params")
        profiles = st.multiselect("Profile", sorted(p for p in df["role_profile"].dropna().unique() if p),
                                  placeholder="All profiles", key="apps_profiles")
        search = st.text_input("Search", placeholder="Company, role, status…", key="apps_search",
                               icon=":material/search:")

view = df
if outcome and outcome != "All":
    view = view[view["outcome"] == outcome]
days = {"Today": 0, "7 days": 6, "30 days": 29}.get(period or "All time")
if days is not None:
    view = view[view["date"] >= date.today() - timedelta(days=days)]
if profiles:
    view = view[view["role_profile"].isin(profiles)]
if search:
    s = search.lower()
    view = view[view[["company", "role", "status", "search_query"]].astype(str)
                .apply(lambda col: col.str.lower().str.contains(s, regex=False)).any(axis=1)]

# ------------------------------------------------- selection toolbar
# The table's selection is in session state before the table is drawn, so
# the action buttons can sit above it.
_prev = st.session_state.get("apps_table")
_sel_rows = list(getattr(getattr(_prev, "selection", None), "rows", None) or
                 ((_prev or {}).get("selection", {}).get("rows", []) if isinstance(_prev, dict) else []))
_sel_rows = [i for i in _sel_rows if i < len(view)]
sel = view.iloc[_sel_rows] if _sel_rows else view.iloc[0:0]
sel_ids = [str(i) for i in sel["id"]]
inc_ids = [str(i) for i in sel[sel["outcome"] == "Incomplete"]["id"]]
not_applied = [str(i) for i in sel[sel["outcome"] != "Applied"]["id"]]
undoable = [str(r["id"]) for _, r in sel.iterrows() if D.last_undo(D.tracker_row(str(r["id"])) or {})]

A.undo_bar()
with st.container(horizontal=True, vertical_alignment="center"):
    st.caption(f"{len(view)} of {len(df)} applications · "
               + (f"**{len(sel_ids)} selected**" if sel_ids else "tick rows to act on them"))
    if st.button(f"Retry ({len(inc_ids)})", icon=":material/refresh:", disabled=not inc_ids, key="tb_retry",
                 help="Run the agent again on the selected Incomplete rows."):
        A.request("retry", inc_ids, df)
    if st.button(f"Mark as applied ({len(not_applied)})", icon=":material/check:", disabled=not not_applied,
                 key="tb_applied", help="Only after you submitted these yourself."):
        A.request("applied", not_applied, df)
    if st.button(f"Archive ({len(inc_ids)})", icon=":material/archive:", disabled=not inc_ids, key="tb_archive"):
        A.request("archive", inc_ids, df)
    if st.button(f"Undo last change ({len(undoable)})", icon=":material/undo:", disabled=not undoable,
                 key="tb_undo", help="Puts each selected row back to how it was before its last Mark as applied / Archive."):
        for tid in undoable:
            D.undo_row(tid)
        st.toast(f"Restored {len(undoable)} row(s)", icon=":material/undo:")
        st.rerun()

table = view[["id", "date", "company", "role", "outcome", "what", "task", "ats_url"]].copy()
table["outcome"] = table["outcome"].map(lambda o: [o])
event = st.dataframe(
    table,
    hide_index=True,
    height=460,
    on_select="rerun",
    selection_mode="multi-row",
    key="apps_table",
    # Fixed pixel widths keep every column on screen; long text ends in "…"
    # and shows in full on hover or in the details panel below.
    column_config={
        "id": st.column_config.TextColumn("#", width=45, pinned=True),
        "date": st.column_config.DateColumn("Date", format="MMM D", width=62),
        "company": st.column_config.TextColumn("Company", width=110, pinned=True),
        "role": st.column_config.TextColumn("Role", width=170),
        "outcome": st.column_config.MultiselectColumn(
            "Outcome", options=["Applied", "Incomplete", "Archived", "Other"],
            color=["green", "orange", "gray", "blue"], width=92),
        "what": st.column_config.TextColumn("What happened", width=200),
        "task": st.column_config.TextColumn("Your next step", width=200),
        "ats_url": st.column_config.LinkColumn("Page", display_text=":material/open_in_new:", width=46),
    },
    alt="Filtered list of job applications",
)

rows = event.selection.rows
if len(rows) != 1:
    if len(rows) > 1:
        st.caption("Select a single row to see its details.")
    st.stop()

r = view.iloc[rows[0]]
tid = str(r["id"])
with st.container(border=True):
    st.subheader(f"#{tid} · {r['company']}")
    st.caption(r["role"])
    st.markdown(f":material/info: **What happened:** {r['what']}")
    st.markdown(f":material/task_alt: **Your next step:** {r['task']}")
    st.table({
        ":material/flag: Raw status": r["status"] or "-",
        ":material/person: Profile": r["role_profile"] or "-",
        ":material/search: Query": r["search_query"] or "-",
        ":material/event: Date": str(r["date"]),
        ":material/link: Posting": f"[{D.host_of(r['jd_url'])}]({r['jd_url']})" if r["jd_url"] else "-",
        ":material/language: ATS page": f"[{r['host']}]({r['ats_url']})" if r["ats_url"] else "-",
    }, border="horizontal", width="stretch")
    if r.get("notes"):
        with st.expander("History / notes", icon=":material/history:"):
            for part in str(r["notes"]).split(" | "):
                st.markdown(f"- {part}")
    log = D.latest_retry_log(tid)
    if log:
        st.caption("Latest retry log")
        st.code(D.read_text_tail(D.Path(log), 1500) or "(starting…)", language="text", wrap_lines=True)
