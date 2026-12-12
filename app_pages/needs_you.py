"""To-do list: every application the agent couldn't finish, what happened,
and exactly what you need to do about it."""
import streamlit as st

import ui_actions as A
import ui_data as D
import paths

D.run_state()  # initializes retry_procs etc.
df = D.tracker_df()
inc = df[df["outcome"] == "Incomplete"].copy()
if inc.empty:
    st.success("Nothing is waiting on you. Every application went through or was archived.",
               icon=":material/done_all:")
    st.stop()

A.undo_bar()

GROUPS = D.TODO_GROUPS
inc["group"] = inc["todo"]
counts = inc["group"].value_counts()
present = [g for g in GROUPS if g in counts]

with st.container(horizontal=True):
    for g in present:
        icon, label, _ = GROUPS[g]
        st.metric(label, int(counts[g]), icon=icon, border=True)

pick = st.pills("Show", [GROUPS[g][1] for g in present], selection_mode="multi",
                default=[GROUPS[g][1] for g in present], key="todo_pick")


def attempt_history(r) -> None:
    attempts = D.attempts_for(r["company"], [r["ats_url"], r["jd_url"], r.get("last_step_url") or ""])
    with st.expander(f"What the agent tried ({len(attempts)} attempt{'s' if len(attempts) != 1 else ''})",
                     icon=":material/history:"):
        if not attempts:
            st.caption("No recorded attempts. This row predates the learning log.")
        for i, e in enumerate(attempts[:6]):
            what, _ = D.explain(e.get("reason") or ("Applied" if e.get("ok") else ""), D.host_of(e.get("url", "")))
            when = (e.get("ts") or "").replace("T", " ")[:16]
            st.markdown(f"**{when}** · {':green[Applied]' if e.get('ok') else what}")
            meta = []
            if e.get("url"):
                meta.append(f"[{D.host_of(e['url'])}]({e['url']})")
            if e.get("unanswered"):
                meta.append("couldn't answer: " + ", ".join(f"“{q}”" for q in e["unanswered"][:3]))
            if meta:
                st.caption(" · ".join(meta))
            png = (e.get("artifacts") or {}).get("screenshot_path")
            if i == 0 and png and paths.data_path(png).exists():
                st.image(str(paths.data_path(png)), width=520,
                         alt=f"Screenshot of where the latest attempt for {r['company']} stopped")
        tid = str(r["id"])
        rlog = D.latest_retry_log(tid)
        if rlog:
            st.caption("Latest retry log")
            st.code(D.read_text_tail(D.Path(rlog), 1500) or "(waiting in the queue…)",
                    language="text", wrap_lines=True)


def todo_card(r, group: str) -> None:
    tid = str(r["id"])
    with st.container(border=True):
        st.markdown(f"**#{tid} · {r['company']}** · {r['role']}")
        st.caption(f"{r['date']} · {r['host'] or 'unknown site'}")
        st.markdown(f":material/info: **What happened:** {r['what']}")
        st.markdown(f":material/task_alt: **Your task:** {r['task']}")
        with st.container(horizontal=True):
            if r["ats_url"]:
                st.link_button("Open page", r["ats_url"], icon=":material/open_in_new:",
                               type="secondary")
            if r["need"] == "answer":
                st.page_link("app_pages/learn.py", label="Teach answer", icon=":material/quiz:")
            if group == "info" and r["need"] in ("password", "govt_id", "dob", "personal"):
                st.page_link("app_pages/settings.py", label="Open secrets", icon=":material/key:")
            if group == "verify":
                if st.button("I verified the email — continue", icon=":material/mark_email_read:",
                             key=f"todo_verified_{tid}", type="primary",
                             help="The agent signs in and finishes the application."):
                    A.request("retry", [tid], df)
            elif group in ("retry", "info"):
                if st.button("Retry", icon=":material/refresh:", key=f"todo_retry_{tid}",
                             type="primary" if group == "retry" else "secondary"):
                    A.request("retry", [tid], df)
            if group == "manual":
                if st.button("Retry and wait for me", icon=":material/front_hand:", key=f"todo_wait_{tid}",
                             type="primary",
                             help="The agent redoes everything it can and pauses on the step only you can do "
                                  "(PIN, CAPTCHA), bringing that Chrome tab to the front."):
                    A.request("retry_wait", [tid], df)
            if group not in ("cleanup", "verify", "retry", "wait"):
                if st.button("Mark as applied", icon=":material/check:", key=f"todo_applied_{tid}",
                             help="Only after you submitted it yourself."):
                    A.request("applied", [tid], df)
            if st.button("Archive", icon=":material/archive:", key=f"todo_archive_{tid}",
                         type="primary" if group == "cleanup" else "tertiary"):
                A.request("archive", [tid], df)
        attempt_history(r)


for g in present:
    if GROUPS[g][1] not in (pick or []):
        continue
    icon, label, hint = GROUPS[g]
    rows = inc[inc["group"] == g]
    head, act = st.columns([4, 1], vertical_alignment="bottom")
    head.subheader(f"{icon} {label} · {len(rows)}")
    head.caption(hint)
    if g == "retry" and act.button("Retry all", icon=":material/refresh:", key="todo_retry_all",
                                   width="stretch", help="Starts one retry per row in the background."):
        A.request("retry", [str(t) for t in rows["id"]], df)
    if g == "cleanup" and act.button("Archive all", icon=":material/archive:", key="todo_archive_all",
                                     width="stretch"):
        A.request("archive", [str(t) for t in rows["id"]], df)
    for _, r in rows.iterrows():
        todo_card(r, g)
