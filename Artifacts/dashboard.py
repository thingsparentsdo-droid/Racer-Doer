import streamlit as st
import pandas as pd
import database
import manager
from datetime import datetime

st.set_page_config(page_title="FadVent Dashboard", layout="wide")

st.title("🗓️ FadVent Visualization Dashboard")

# Fetch data
@st.cache_data
def load_data():
    fads = database.get_all_fads()
    return fads

data = load_data()

if not data:
    st.warning("No data available. Please add some fads via the CLI first.")
else:
    df = pd.DataFrame([{
        'id': f['id'],
        'name': f['name'],
        'description': f['description'],
        'start_date': pd.to_datetime(f['start_date']),
        'end_date': pd.to_datetime(f['end_date']) if f['end_date'] else pd.NaT,
        'category': f['category']
    } for f in data])

# Sidebar filters
category_filter = st.sidebar.multiselect("Select Categories", df['category'].unique(), default=df['category'].unique())
df = df[df['category'].isin(category_filter)]

st.sidebar.header("Metrics")
avg_dur = manager.FadManager.get_fad_summary()['avg_duration']
st.sidebar.metric("Avg Fad Duration", f"{avg_dur} days")

# Main UI
col1, col2 = st.columns(2)

with col1:
    st.subheader("Trend Distribution")
    st.bar_chart(df['category'].value_counts())

with col2:
    st.subheader("Fad Timeline")
    # Simple way to visualize start dates
    st.line_chart(df.set_index('start_date')['name'])

st.subheader("Detailed View")
st.dataframe(df)

if st.button("Refresh Data"):
    st.rerun()
