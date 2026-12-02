import concurrent.futures

import pandas as pd
import requests as rq
import streamlit as st

from pangolin_auth import PangolinSessionExpiredError
import tims_api


def upload_entry(
    entry: pd.Series,
    username: str,
    tims_name: str,
    session: rq.Session,
) -> dict:
    return tims_api.create_entry(
        session=session,
        tims_name=tims_name,
        uuid=username,
        project_id=int(entry["Project Code"]),
        issue_id=int(entry["Issue Code"]),
        entry_date=entry["Date"],
        duration=float(entry["Duration"]),
        comment=str(entry["Description"] or ""),
    )


def upload_record(
    entries: pd.DataFrame,
    username: str,
    tims_name: str,
    session: rq.Session,
) -> bool:
    def upload_wrapper(entry: pd.Series):
        try:
            upload_entry(entry, username, tims_name, session)
            return None, entry
        except Exception as exc:
            return exc, entry

    total_entries = len(entries)
    if total_entries == 0:
        st.info("No entries to upload.")
        return True

    progress_bar = st.progress(0)
    status_text = st.empty()
    failed = []
    session_expired = False

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = [
            executor.submit(upload_wrapper, entry)
            for _, entry in entries.iterrows()
        ]

        completed = 0
        for future in concurrent.futures.as_completed(futures):
            exc, entry = future.result()
            if exc is not None:
                if isinstance(exc, PangolinSessionExpiredError):
                    session_expired = True
                row = entry.to_dict()
                row["Error"] = str(exc)
                failed.append(row)

            completed += 1
            progress_bar.progress(completed / total_entries)
            status_text.text(f"Uploading entry {completed} of {total_entries}...")

    if session_expired:
        raise PangolinSessionExpiredError(
            "Your Pangolin session expired during upload. Please re-authenticate with a new OTP."
        )

    if failed:
        st.warning(
            f"Uploaded {total_entries - len(failed)} of {total_entries} entries; "
            f"{len(failed)} failed."
        )
        with st.expander("Failed Uploads", expanded=True):
            st.dataframe(pd.DataFrame(failed))
        return False

    st.success(f"Upload complete! Uploaded {total_entries} entries.")
    return True
