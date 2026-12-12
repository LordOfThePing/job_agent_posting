from datetime import date, timedelta

import pandas as pd
import streamlit as st

import ui_data as D

df = D.tracker_df()
learn = D.load_learnings()
cfg = D.load_config()
today = date.today()

if df.empty:
    st.info("No applications logged yet. Start a run from the **Run** page.", icon=":material/info:")
    st.stop()

applied = df[df["outcome"] == "Applied"]
open_inc = df[df["outcome"] == "Incomplete"]
needs_user = open_inc[~open_inc["need"].isin(["none", "agent", "site"])]

daily = D.daily_counts(df, days=30)
applied_series = daily[daily["outcome"] == "Applied"]["applications"].tolist()
inc_series = daily[daily["outcome"] == "Incomplete"]["applications"].tolist()

applied_today = int((applied["date"] == today).sum())
applied_yday = int((applied["date"] == today - timedelta(days=1)).sum())
last14 = df[(df["date"] >= today - timedelta(days=13)) & df["outcome"].isin(["Applied", "Incomplete"])]
rate14 = (last14["outcome"] == "Applied").mean() * 100 if len(last14) else 0.0
cap = int(cfg.get("daily_application_cap", 20))

# ------------------------------------------------------------------ KPIs
with st.grid(5, gap="small"):
    st.metric("Applied today", f"{applied_today} / {cap}", applied_today - applied_yday,
              delta_description="vs yesterday", border=True, height="stretch",
              chart_data=applied_series[-14:], chart_type="bar",
              help="Successful submissions today against the daily cap in config.json.")
    st.metric("Applied, all time", len(applied), border=True, height="stretch",
              chart_data=applied_series, chart_type="area",
              help="Rows in job_tracker.json with status Applied. Sparkline: last 30 days.")
    st.metric("Open incompletes", len(open_inc), border=True, height="stretch",
              chart_data=inc_series, chart_type="bar",
              help="Attempts that didn't submit and aren't archived.")
    st.metric("Waiting on you", len(needs_user), border=True, height="stretch",
              help="Incompletes the agent can't finish without something from you (password, DNI, an answer…).")
    st.metric("Success rate (14 days)", f"{rate14:.0f}%", border=True, height="stretch",
              help="Applied ÷ (applied + incomplete) over the last 14 days.")

# ------------------------------------------------------------ main row
left, right = st.columns([3, 2], gap="medium")

with left:
    with st.container(border=True):
        st.markdown("**Applications per day** · last 30 days")
        wide = daily.pivot(index="date", columns="outcome", values="applications").reset_index()
        st.bar_chart(wide, x="date", y=["Applied", "Incomplete"], color=["#059669", "#EA580C"], stack=True,
                     height=260, x_label="", y_label="",
                     alt="Applications per day over the last 30 days, applied vs incomplete")

    with st.container(border=True):
        st.markdown("**Applied by role profile**")
        by_profile = (applied.groupby("role_profile").size().sort_values(ascending=False)
                      .rename("applied").reset_index())
        st.bar_chart(by_profile, x="role_profile", y="applied", horizontal=True, height=240,
                     x_label="", y_label="", alt="Applications submitted per role profile")

with right:
    with st.container(border=True):
        st.markdown("**Waiting on you**")
        if needs_user.empty:
            st.success("Nothing blocked on you.", icon=":material/done_all:")
        else:
            for todo in [g for g in D.TODO_GROUPS if g in set(needs_user["todo"])]:
                group = needs_user[needs_user["todo"] == todo]
                icon, label, hint = D.TODO_GROUPS[todo]
                companies = ", ".join(group["company"].head(4))
                more = f" +{len(group) - 4}" if len(group) > 4 else ""
                st.markdown(f"{icon} **{label}** · {len(group)}  \n:gray[{companies}{more}]", help=hint)
        st.page_link("app_pages/needs_you.py", label="Open Needs you", icon=":material/arrow_forward:")

    with st.container(border=True):
        st.markdown("**What the agent knows**")
        hosts = learn.get("hosts", {})
        st.table({
            ":material/quiz: Questions to teach": len(learn.get("unanswered", {})),
            ":material/school: Taught / confirmed answers": len(learn.get("field_answers", {})),
            ":material/category: Cached classifications": len(learn.get("field_categories", {})),
            ":material/language: ATS hosts seen": len(hosts),
            ":material/link_off: Dead URLs skipped": len(learn.get("dead_urls", {})),
        }, border="horizontal", width="stretch")
        st.page_link("app_pages/learn.py", label="Open Learnings", icon=":material/arrow_forward:")

# ------------------------------------------------------------ recent activity
with st.container(border=True):
    st.markdown("**Recent activity**")
    recent = df.head(15)[["id", "date", "company", "role", "role_profile", "outcome", "what", "ats_url"]].copy()
    recent["outcome"] = recent["outcome"].map(lambda o: [o])  # badge column takes lists
    st.dataframe(
        recent,
        hide_index=True,
        column_config={
            "id": st.column_config.TextColumn("#", width=45),
            "date": st.column_config.DateColumn("Date", format="MMM D", width=70),
            "company": st.column_config.TextColumn("Company", width=120),
            "role": st.column_config.TextColumn("Role", width=180),
            "role_profile": st.column_config.TextColumn("Profile", width=100),
            "outcome": st.column_config.MultiselectColumn(
                "Outcome", options=["Applied", "Incomplete", "Archived"],
                color=["green", "orange", "gray"], width=100),
            "what": st.column_config.TextColumn("What happened", width=250),
            "ats_url": st.column_config.LinkColumn("Page", display_text=":material/open_in_new:", width=50),
        },
        alt="The 15 most recent applications",
    )
    st.page_link("app_pages/applications.py", label="All applications", icon=":material/arrow_forward:")
