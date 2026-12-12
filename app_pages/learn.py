import pandas as pd
import streamlit as st

import learnings as L
import ui_data as D

data = D.load_learnings()
if not data:
    st.info("No learnings yet — they're recorded on every run.", icon=":material/info:")
    st.stop()

unanswered = data.get("unanswered", {})
hosts = data.get("hosts", {})
answers = data.get("field_answers", {})

with st.container(horizontal=True):
    st.metric("Questions to teach", len(L.open_questions()), icon=":material/quiz:", border=True)
    st.metric("Known answers", len(answers), icon=":material/school:", border=True)
    st.metric("Cached classifications", len(data.get("field_categories", {})), icon=":material/category:", border=True)
    st.metric("ATS hosts seen", len(hosts), icon=":material/language:", border=True)
    st.metric("Dead URLs", len(data.get("dead_urls", {})), icon=":material/link_off:", border=True)

# Token priority (the user, 2026-12-02): code rules first, Jev second, Claude last.
import usage as U  # noqa: E402
import paths  # noqa: E402

_u = U.summary(14)
_t = _u["tiers"]
_total = sum(_t.values()) or 1
with st.container(border=True):
    st.markdown("**:material/savings: Who decided things · last 14 days** — goal: as much as possible by code, "
                "then Jev, Claude only when nothing else can")
    with st.container(horizontal=True):
        st.metric("By code rules / caches", _t.get("rule", 0), border=True, icon=":material/code:",
                  help="Built-in rules, taught answers, cached Jev classifications and cached screening verdicts. No tokens.")
        st.metric("Jev calls", _t.get("jev", 0), border=True, icon=":material/bolt:",
                  help="Posting screening and form questions no rule could answer. Answers that lead to a submit are learned.")
        st.metric("Claude calls", _t.get("claude", 0), border=True, icon=":material/smart_toy:",
                  help="Only the 'Tell the agent about yourself' chat below.")
        st.metric("Handled by code", f"{round(100 * _t.get('rule', 0) / _total)}%", border=True,
                  icon=":material/trending_up:")
    if _u["by_where"]:
        st.dataframe(
            pd.DataFrame([{"Where": w, "Code": c.get("rule", 0), "Jev": c.get("jev", 0), "Claude": c.get("claude", 0)}
                          for w, c in sorted(_u["by_where"].items())]),
            hide_index=True, alt="Decisions per place, by tier")

tab = st.segmented_control("View", ["Teach", "ATS hosts", "Known answers", "Recent failures", "Dead URLs"],
                           default="Teach", key="learn_view", bind="query-params")

if tab == "Teach":
    import teach_chat as T

    L._store = None
    open_qs = L.open_questions()
    chat = st.session_state.setdefault("teach_chat", [])
    st.session_state.setdefault("teach_proposals", {})

    with st.container(border=True):
        st.markdown(f"##### :material/forum: Tell the agent about yourself · {len(open_qs)} open question(s)")
        st.caption("Write about your career in your own words. Claude proposes answers for the questions the agent "
                   "got stuck on and asks back when it needs more. Nothing is saved until you press **Teach selected**.")
        if open_qs:
            with st.expander("Questions the agent is stuck on", icon=":material/help:"):
                for q, meta in open_qs:
                    opts = meta.get("options") or []
                    st.markdown(f"- **{q}** · seen {meta.get('count', 0)}×"
                                + (f" · options: {', '.join(map(str, opts[:8]))}" if opts else ""))
        if not chat:
            with st.chat_message("assistant"):
                st.markdown("Hi! Tell me about your experience — or just say *what do you need to know?* "
                            "and I'll go through the open questions with you.")
        for m in chat:
            with st.chat_message(m["role"]):
                st.markdown(m["content"])

        props = st.session_state.teach_proposals
        if props:
            st.markdown("**Proposed answers** — untick or edit before teaching")
            pdf = pd.DataFrame([{"Teach": True, "Question": q, "Answer": p["answer"], "Why": p.get("why", "")}
                                for q, p in props.items()])
            edited = st.data_editor(pdf, hide_index=True, key="teach_props_editor", width="stretch",
                                    disabled=["Question", "Why"],
                                    column_config={"Teach": st.column_config.CheckboxColumn(width="small"),
                                                   "Question": st.column_config.TextColumn(width=240),
                                                   "Answer": st.column_config.TextColumn(width=240)})
            c1, c2 = st.columns([1, 4])
            if c1.button("Teach selected", type="primary", icon=":material/school:"):
                n = 0
                for _, r in edited.iterrows():
                    if r["Teach"] and str(r["Answer"]).strip():
                        L.teach(r["Question"], str(r["Answer"]).strip())
                        n += 1
                st.session_state.teach_proposals = {}
                st.toast(f"Taught {n} answer(s) — the next run uses them", icon=":material/school:")
                st.rerun()
            if c2.button("Discard proposals", icon=":material/close:"):
                st.session_state.teach_proposals = {}
                st.rerun()

        if not T.available():
            st.warning("The Claude Code CLI (`claude`) isn't on PATH, so the chat can't run. "
                       "Use the one-question form below.", icon=":material/warning:")
        elif prompt := st.chat_input("e.g. At Middlesoft I built async processing with Azure Service Bus…"):
            chat.append({"role": "user", "content": prompt})
            with st.spinner("Claude is reading your resume and the open questions…"):
                out = T.ask(chat, open_qs)
            T.add_facts(out.get("facts", []))
            msg = out.get("reply", "")
            if out.get("questions"):
                msg += "\n\n" + "\n".join(f"- {q}" for q in out["questions"])
            if out.get("facts"):
                msg += "\n\n_Remembered: " + "; ".join(out["facts"]) + "_"
            chat.append({"role": "assistant", "content": msg})
            for a in out.get("answers", []):
                st.session_state.teach_proposals[a["question"]] = a
            st.rerun()
        if chat and st.button("Start over", icon=":material/restart_alt:"):
            st.session_state.teach_chat = []
            st.session_state.teach_proposals = {}
            st.rerun()

    notes = T.read_notes()
    if notes:
        with st.expander("What the agent remembers about your career (career_notes.md)", icon=":material/psychology:"):
            st.markdown(notes)

    st.markdown("##### Teach one question directly")
    if not open_qs:
        st.success("Nothing to teach right now — the agent can answer every question it has seen.",
                   icon=":material/done_all:")
    else:
        rows = open_qs
        tdf = pd.DataFrame([{
            "Question": k, "Seen": v.get("count", 0), "Type": v.get("kind", ""),
            "Options": ", ".join(v.get("options", [])[:6]), "Sites": ", ".join(v.get("hosts", [])[:3]),
        } for k, v in rows])
        ev = st.dataframe(tdf, hide_index=True, on_select="rerun", selection_mode="single-row", key="teach_table",
                          column_config={"Question": st.column_config.TextColumn(width=240),
                                         "Seen": st.column_config.NumberColumn(width="small")},
                          alt="Unanswered form questions, most frequent first")
        sel = ev.selection.rows
        default_q = rows[sel[0]][0] if sel else ""
        with st.form("teach_form", border=True):
            q = st.text_input("Question", value=default_q, help="Exact wording isn't required; case and * are ignored.")
            opts = unanswered.get(default_q, {}).get("options") if default_q else None
            a = (st.selectbox("Answer", opts) if opts else st.text_input("Answer"))
            if st.form_submit_button("Teach", type="primary", icon=":material/school:"):
                if q.strip() and str(a).strip():
                    L._store = None
                    L.teach(q, str(a))
                    st.toast(f"Taught: {q[:50]} → {a}", icon=":material/school:")
                    st.rerun()
                else:
                    st.warning("Fill both question and answer.")

elif tab == "ATS hosts":
    hdf = pd.DataFrame([{
        "Host": h, "Vendor": v.get("vendor", ""), "Attempts": v.get("attempts", 0), "Applied": v.get("applied", 0),
        "Success": (v.get("applied", 0) / v["attempts"] * 100) if v.get("attempts") else 0.0,
        "Top failure": max(v.get("reasons", {}).items(), key=lambda kv: kv[1], default=("", 0))[0],
        "Last": v.get("last", ""),
    } for h, v in hosts.items()]).sort_values("Attempts", ascending=False)
    st.dataframe(hdf, hide_index=True, height=520, column_config={
        "Success": st.column_config.ProgressColumn("Success", min_value=0, max_value=100, format="%.0f%%"),
        "Top failure": st.column_config.TextColumn(width=240),
    }, alt="Application attempts and success rate per ATS host")

elif tab == "Known answers":
    adf = pd.DataFrame([{
        "Question": k, "Answer": v.get("answer"), "Source": v.get("source"),
        "Confirmed": v.get("confirmed", 0), "Failed": v.get("failed", 0),
    } for k, v in answers.items()])
    if adf.empty:
        st.caption("No taught or confirmed answers yet.")
    else:
        st.dataframe(adf, hide_index=True, column_config={"Question": st.column_config.TextColumn(width=240)},
                     alt="Answers taught by you or confirmed by successful submissions")
    pats = data.get("success_patterns", {})
    if any(pats.values()):
        st.markdown("**Learned \"application submitted\" patterns**")
        st.dataframe(pd.DataFrame([{"Host": h, "Pattern": p} for h, ps in pats.items() for p in ps]),
                     hide_index=True, alt="Regex patterns that mark a successful submission")

elif tab == "Recent failures":
    events = [e for e in reversed(data.get("events", [])) if not e.get("ok")][:60]
    fdf = pd.DataFrame([{
        "When": e.get("ts", "")[:16].replace("T", " "), "Company": e.get("company", ""), "Host": e.get("host", ""),
        "What happened": D.explain(e.get("reason", ""), e.get("host", ""))[0], "Unanswered": ", ".join(e.get("unanswered", [])[:3]),
        "Screenshot": (e.get("artifacts") or {}).get("screenshot_path", ""),
    } for e in events])
    ev = st.dataframe(fdf, hide_index=True, height=420, on_select="rerun", selection_mode="single-row",
                      key="fail_table", column_config={"What happened": st.column_config.TextColumn(width=240),
                                                       "Screenshot": None},
                      alt="Most recent failed application attempts")
    if ev.selection.rows:
        shot = fdf.iloc[ev.selection.rows[0]]["Screenshot"]
        if shot and paths.data_path(shot).exists():
            st.image(str(paths.data_path(shot)), alt="Screenshot of the page where the attempt stopped")
        else:
            st.caption("No screenshot saved for this attempt.")

else:
    dead = data.get("dead_urls", {})
    st.dataframe(pd.DataFrame([{"URL": u, "Reason": d.get("reason"), "Since": d.get("at", "")[:10]}
                               for u, d in dead.items()]),
                 hide_index=True, column_config={"URL": st.column_config.LinkColumn(width=240)},
                 alt="Posting URLs the agent will never retry")
