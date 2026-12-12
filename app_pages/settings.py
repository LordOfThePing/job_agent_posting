from datetime import date

import pandas as pd
import streamlit as st

import ui_data as D

cfg = D.load_config()
section = st.segmented_control("Section", ["Searches", "Secrets", "Created accounts"], default="Searches",
                               key="settings_section", bind="query-params")

if section == "Searches":
    profiles = list(cfg.get("role_profiles_enabled", {}).keys())
    with st.form("cfg_form", border=False):
        with st.container(border=True):
            st.markdown("**Run limits**")
            with st.container(horizontal=True, vertical_alignment="bottom"):
                cap = st.number_input("Daily application cap", 1, 200, int(cfg.get("daily_application_cap", 20)))
                opts = list(cfg.get("date_posted_options", {}).keys()) or ["past_week"]
                cur = cfg.get("date_posted_filter", "past_week")
                posted = st.selectbox("Posted within", opts, index=opts.index(cur) if cur in opts else 0,
                                      format_func=lambda k: cfg.get("date_posted_options", {}).get(k, {}).get("label", k))
                dupe = st.number_input("Re-apply after (days)", 1, 365, int(cfg.get("duplicate_check_days_threshold", 30)),
                                       help="Same-company duplicate guard used by check_company.py.")
            enabled = st.pills("Enabled role profiles", profiles, selection_mode="multi",
                               default=[p for p, on in cfg.get("role_profiles_enabled", {}).items() if on])

        with st.container(border=True):
            st.markdown("**Search queries** · processed top to bottom")
            runs = pd.DataFrame(cfg.get("search_runs", []), columns=["search_query", "role_profile", "max_applications"])
            edited = st.data_editor(
                runs, num_rows="dynamic", hide_index=True, key="runs_editor",
                column_config={
                    "search_query": st.column_config.TextColumn("Search query", required=True, width=240),
                    "role_profile": st.column_config.SelectboxColumn("Role profile", options=profiles, required=True),
                    "max_applications": st.column_config.NumberColumn("Max per run", min_value=0, max_value=50, step=1),
                },
            )

        with st.container(border=True):
            st.markdown("**Exclusions**")
            companies = st.text_area("Excluded companies (one per line)", "\n".join(cfg.get("excluded_companies", [])))
            keywords = st.text_area("Excluded keywords (one per line)", "\n".join(cfg.get("excluded_keywords", [])))

        if st.form_submit_button("Save config.json", type="primary", icon=":material/save:"):
            cfg["daily_application_cap"] = int(cap)
            cfg["date_posted_filter"] = posted
            cfg["duplicate_check_days_threshold"] = int(dupe)
            cfg["role_profiles_enabled"] = {p: p in (enabled or []) for p in profiles}
            cfg["search_runs"] = [
                {"search_query": r["search_query"], "role_profile": r["role_profile"],
                 "max_applications": int(r["max_applications"] or 0)}
                for r in edited.to_dict("records") if r.get("search_query")
            ]
            cfg["excluded_companies"] = [c.strip() for c in companies.splitlines() if c.strip()]
            cfg["excluded_keywords"] = [k.strip() for k in keywords.splitlines() if k.strip()]
            D.save_config(cfg)
            st.toast("Saved config.json", icon=":material/save:")

elif section == "Secrets":
    st.caption("Values the agent writes into forms when they're required. Saved to `secrets.json` (gitignored). "
               "Leave a field empty to keep those applications blocked instead of auto-filling.")
    sec = D.load_secrets()
    genders = ["", "Masculino", "Femenino", "No binario", "Prefiero no decirlo", "Otro"]
    if sec.get("gender") and sec["gender"] not in genders:
        genders.append(sec["gender"])
    try:
        dob_default = date.fromisoformat(sec.get("date_of_birth") or "")
    except ValueError:
        dob_default = None
    with st.form("secrets_form"):
        c1, c2 = st.columns(2)
        with c1:
            st.markdown("**Identity documents**")
            dni = st.text_input("DNI", sec.get("dni", ""))
            cuil = st.text_input("CUIL", sec.get("cuil", ""), placeholder="20-12345678-9")
            cuit = st.text_input("CUIT", sec.get("cuit", ""))
            passport = st.text_input("Passport number", sec.get("passport_number", ""))
        with c2:
            st.markdown("**Personal details**")
            dob = st.date_input("Date of birth", dob_default, min_value=date(1940, 1, 1), max_value=date.today(),
                                format="YYYY-MM-DD")
            gender = st.selectbox("Gender", genders, index=genders.index(sec.get("gender", "") or ""))
            nationality = st.text_input("Nationality", sec.get("nationality", "Argentina") or "Argentina")
            doc_type = st.text_input("Document type", sec.get("document_type", "DNI") or "DNI")
        st.markdown("**Where you live**")
        l1, l2, l3 = st.columns(3)
        province = l1.text_input("Province", sec.get("province", "") or "Buenos Aires")
        city = l2.text_input("City / localidad", sec.get("city", ""), placeholder="Ingeniero Maschwitz",
                             help="Used for 'Localidad' / 'Ciudad' dropdowns. If a form's list lacks it, the partido is tried.")
        partido = l3.text_input("Partido", sec.get("partido", ""), placeholder="Escobar")
        a1, a2 = st.columns([3, 1])
        address1 = a1.text_input("Street address", sec.get("address_line1", ""), placeholder="Street and number",
                                 help="Workday and other strict forms require it.")
        postal = a2.text_input("Postal code", sec.get("postal_code", ""), placeholder="1623")
        st.markdown("**Accounts**")
        master = st.text_input("password_master", sec.get("password_master", ""), type="password",
                               help="Per-site passwords are derived from this for Workday / iCIMS / Avature accounts. "
                                    "Keep it stable so re-runs reach the same accounts.")
        if st.form_submit_button("Save secrets.json", type="primary", icon=":material/save:"):
            D.save_secrets({
                "dni": dni.strip(), "cuil": cuil.strip(), "cuit": cuit.strip(), "passport_number": passport.strip(),
                "password_master": master.strip(), "gender": gender, "date_of_birth": dob.isoformat() if dob else "",
                "nationality": nationality.strip() or "Argentina", "document_type": doc_type.strip() or "DNI",
                "province": province.strip(), "city": city.strip(), "partido": partido.strip(),
                "address_line1": address1.strip(), "postal_code": postal.strip(),
                "password_vendor_overrides": sec.get("password_vendor_overrides", {}) or {},
            })
            st.toast("Saved — the next retry uses these values", icon=":material/save:")
    missing = [lbl for lbl, k in (("DNI", "dni"), ("Date of birth", "date_of_birth"), ("password_master", "password_master"))
               if not sec.get(k)]
    if missing:
        st.warning(f"Not set: {', '.join(missing)}. Applications that require them stay blocked.", icon=":material/info:")

else:
    accts = D.load_created_accounts()
    if not accts:
        st.info("No accounts created yet. Set `password_master` in Secrets and retry a Workday / iCIMS row.",
                icon=":material/info:")
    else:
        st.dataframe(pd.DataFrame([{
            "Site": a.get("vendor", ""), "Email": a.get("email", ""), "Created": a.get("created_at", ""),
            "Posting": a.get("posting_url", ""),
        } for a in accts]), hide_index=True,
            column_config={"Posting": st.column_config.LinkColumn(display_text=":material/open_in_new:")},
            alt="ATS accounts the agent created")
        st.caption("Passwords are stored in `account_credentials.json` (not in git).")
        with st.expander("Show a password", icon=":material/visibility:"):
            pick = st.selectbox("Account", accts, format_func=lambda a: f"{a.get('vendor', '')} · {a.get('email', '')}",
                                index=None, placeholder="Pick an account", key="acct_show")
            if pick:
                st.code(pick.get("password", ""), language=None)

    # the user's own accounts (e.g. one he made by hand with his main address):
    # the newest row for a site wins, so the agent signs in with it next time.
    with st.form("acct_add", border=True):
        st.markdown("**Add or replace an account the agent should use**")
        st.caption("For a site where you already have an account. The agent signs in with the newest account saved for that site.")
        sites = sorted({a.get("vendor", "") for a in accts if a.get("vendor")})
        c1, c2, c3 = st.columns(3)
        site = c1.selectbox("Site", sites, index=None, accept_new_options=True,
                            placeholder="e.g. pwc_wd3_myworkdayjobs_com or a URL",
                            help="Pick a site the agent already knows, or paste the site's address.")
        email = c2.text_input("Email", placeholder="you@gmail.com")
        pw = c3.text_input("Password", type="password")
        if st.form_submit_button("Save account", icon=":material/save:", type="primary"):
            if not (site and email and pw):
                st.error("Fill site, email and password.")
            else:
                import credentials as _creds
                s = site.strip()
                if "://" in s:
                    s = s.split("/")[2]
                _creds.record_created_account(s, email.strip(), pw, notes="added by the user in Settings")
                st.toast(f"Saved — the agent will sign in to {s} as {email.strip()}", icon=":material/check:")
                st.rerun()
