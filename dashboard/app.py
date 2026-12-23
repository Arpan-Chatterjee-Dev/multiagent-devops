"""Shipyard approval dashboard (Streamlit). Talks to the Shipyard API with HTTP Basic auth.

Run: streamlit run dashboard/app.py
"""

import os

import httpx
import streamlit as st
from dotenv import load_dotenv

load_dotenv()
API = os.getenv("SHIPYARD_API_URL", "http://localhost:8000")

st.set_page_config(page_title="Shipyard", layout="wide")


def call(method: str, path: str, **kwargs):
    """Call the Shipyard API with the dashboard user's credentials."""
    user, password = st.session_state["auth"]
    response = httpx.request(method, f"{API}/api{path}", auth=(user, password), timeout=30, **kwargs)
    if response.status_code == 401:
        st.session_state.pop("auth", None)
        st.error("Login expired or invalid.")
        st.stop()
    return response


if "auth" not in st.session_state:
    st.title("Shipyard login")
    with st.form("login"):
        name = st.text_input("User")
        password = st.text_input("Password", type="password")
        if st.form_submit_button("Sign in"):
            st.session_state["auth"] = (name, password)
            st.rerun()
    st.stop()

st.sidebar.write(f"Signed in as **{st.session_state['auth'][0]}**")
if st.sidebar.button("Sign out"):
    st.session_state.pop("auth")
    st.rerun()
page = st.sidebar.radio("View", ["Approval queue", "Activity feed", "PR trace", "Policy"])

if page == "Approval queue":
    st.header("Pending approvals")
    rows = call("GET", "/approvals").json()
    if not rows:
        st.info("Nothing waiting for approval.")
    for row in rows:
        with st.container(border=True):
            st.subheader(f"{row['repository']} #{row['pr_number']} @ {row['head_sha'][:7]}")
            st.write(f"Rule `{row['rule_id']}`: {row['reasons']}")
            st.caption(f"Requested {row['requested_at']}")
            left, right = st.columns(2)
            if left.button("Approve and merge", key=f"a{row['id']}"):
                result = call("POST", f"/approvals/{row['id']}/approve")
                (st.success if result.is_success else st.error)(result.text)
            if right.button("Reject", key=f"r{row['id']}"):
                result = call("POST", f"/approvals/{row['id']}/reject")
                (st.success if result.is_success else st.error)(result.text)
    st.subheader("Recently decided")
    st.dataframe([{k: r[k] for k in ("id", "repository", "pr_number", "status", "decided_by", "decided_at")}
                  for r in call("GET", "/approvals", params={"status": "approved"}).json()])

elif page == "Activity feed":
    st.header("Activity")
    for event in call("GET", "/activity").json():
        with st.expander(f"{event['received_at']}  {event['event_type']}.{event['event_action']}  "
                         f"{event['repository']}  [{event['processing_status']}]"):
            st.write("Agent runs", event["agent_runs"])
            st.write("Decisions", event["decisions"])
            st.write("Executions", event["executions"])

elif page == "PR trace":
    repo = st.text_input("Repository (owner/name)", os.getenv("SHIPYARD_TARGET_REPO", ""))
    number = st.number_input("PR number", min_value=1, step=1)
    if st.button("Load") and repo:
        trace = call("GET", f"/prs/{int(number)}", params={"repo": repo}).json()
        for section in ("states", "agent_runs", "decisions", "executions", "approvals"):
            st.subheader(section.replace("_", " ").title())
            st.dataframe(trace[section])

else:
    st.header("Active policy (read from the default branch)")
    response = call("GET", "/policy")
    if response.is_success:
        st.code(response.json()["text"] or "(not found)", language="yaml")
    else:
        st.warning(response.json().get("detail", response.text))
