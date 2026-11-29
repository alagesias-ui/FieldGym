# IMPORT LIBRARIES
# TEST EXPERIMENTAL BRANCH
from datetime import date
import html
import os
import streamlit as st
import pandas as pd
from sqlalchemy import create_engine, text
from dotenv import load_dotenv
import psycopg2
import plotly.express as px

st.set_page_config(
    page_title="FieldGym | Datová platforma",
    page_icon="https://www.fieldgym.cz/files/favicon/favicon.png",
    layout="wide",
    initial_sidebar_state="expanded",
)

# CONNECT TO DATABASE & CACHE DATA
load_dotenv()


def get_database_url() -> str | None:
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        try:
            db_url = st.secrets.get("DATABASE_URL")
        except Exception:
            db_url = None
    return db_url


@st.cache_resource(show_spinner=False)
def get_engine():
    db_url = get_database_url()
    if not db_url:
        st.error("❌ CHYBA: Chybí DATABASE_URL v .env souboru nebo ve Streamlit Secrets!")
        st.stop()

    engine_url = (
        db_url.replace("postgresql://", "postgresql+psycopg2://", 1)
        .replace("postgres://", "postgresql+psycopg2://", 1)
    )
    return create_engine(engine_url, pool_pre_ping=True)


@st.cache_data(ttl=600, show_spinner="Načítání dat z databáze...")
def load_static_data():
    engine = get_engine()
    with engine.connect() as conn:
        # 1. KPIs & Date Range (unfiltered overall summary + slider bounds from fct_fieldgym_data)
        kpi_query = """
        WITH bounds AS (
            SELECT MIN(date_only::date) AS min_date, MAX(date_only::date) AS max_date
            FROM public.fct_fieldgym_data
        ),
        daily AS (
            SELECT date_only::date AS d, COUNT(DISTINCT member_id) AS daily_visitors
            FROM public.fct_fieldgym_data
            GROUP BY date_only::date
        )
        SELECT
            b.min_date,
            b.max_date,
            COUNT(DISTINCT f.member_id) AS members_active_currently,
            COUNT(DISTINCT CASE WHEN f.date_only::date >= (b.max_date - 30) THEN f.member_id END) AS visitors_last_30_days,
            COUNT(DISTINCT CASE WHEN f.date_only::date >= (b.max_date - 60) AND f.date_only::date < (b.max_date - 30) THEN f.member_id END) AS visitors_last_60_30_days,
            COUNT(DISTINCT CASE WHEN f.date_only::date = (b.max_date - 1) THEN f.member_id END) AS visitors_yesterday,
            (SELECT AVG(daily_visitors) FROM daily) AS average_daily_visitors
        FROM public.fct_fieldgym_data f
        CROSS JOIN bounds b
        GROUP BY b.min_date, b.max_date
        """
        df_kpis = pd.read_sql(kpi_query, con=conn)

        # 2. Filter option lists from dedicated dimension/summary tables
        df_activity_opts = pd.read_sql(
            "SELECT DISTINCT activity_type FROM public.fct_favorite_activity_month WHERE activity_type IS NOT NULL ORDER BY activity_type",
            con=conn,
        )
        df_tariff_opts = pd.read_sql(
            "SELECT DISTINCT tariff_type FROM public.fct_favorite_tariffs WHERE tariff_type IS NOT NULL ORDER BY tariff_type",
            con=conn,
        )

        # 3. Churn table (unfiltered)
        df_churn = pd.read_sql(
            "SELECT member_id, total_visits, first_visit, last_visit, days_since_last_visit FROM public.fct_churn",
            con=conn,
        )
        for date_col in ["first_visit", "last_visit"]:
            if date_col in df_churn.columns:
                df_churn[date_col] = pd.to_datetime(df_churn[date_col]).dt.strftime("%d.%m.%Y")
        df_churn.rename(
            columns={
                "member_id": "ID člena",
                "total_visits": "Počet návštěv",
                "days_since_last_visit": "Dny od poslední návštěvy",
                "first_visit": "První návštěva",
                "last_visit": "Poslední návštěva",
            },
            inplace=True,
        )

    list_activities = ["Vše"] + df_activity_opts["activity_type"].dropna().tolist()
    list_tariffs = ["Vše"] + df_tariff_opts["tariff_type"].dropna().tolist()
    return df_kpis, list_activities, list_tariffs, df_churn


@st.cache_data(ttl=600, show_spinner="Aktualizace grafů podle filtrů...")
def load_filtered_charts_data(
    start_date: date,
    end_date: date,
    selected_activity: str,
    selected_tariff: str,
):
    engine = get_engine()
    params: dict[str, object] = {
        "start_date": start_date,
        "end_date": end_date,
    }

    all_clauses = ["date_only::date BETWEEN :start_date AND :end_date"]
    act_share_clauses = ["date_only::date BETWEEN :start_date AND :end_date", "activity_type IS NOT NULL"]
    tariff_share_clauses = ["date_only::date BETWEEN :start_date AND :end_date", "tariff_type IS NOT NULL"]

    if selected_activity != "Vše":
        params["activity"] = selected_activity
        all_clauses.append("activity_type = :activity")
        tariff_share_clauses.append("activity_type = :activity")

    if selected_tariff != "Vše":
        params["tariff"] = selected_tariff
        all_clauses.append("tariff_type = :tariff")
        act_share_clauses.append("tariff_type = :tariff")

    where_all = " AND ".join(all_clauses)
    where_act_share = " AND ".join(act_share_clauses)
    where_tariff_share = " AND ".join(tariff_share_clauses)

    with engine.connect() as conn:
        # 1. Weekly unique visitors trend (all filters apply)
        trend_query = text(f"""
        SELECT
            EXTRACT(ISOYEAR FROM date_only::date)::int AS year,
            EXTRACT(WEEK FROM date_only::date)::int AS week,
            DATE_TRUNC('week', date_only::timestamp)::date AS week_start,
            COUNT(DISTINCT member_id) AS number_of_unique_visitors
        FROM public.fct_fieldgym_data
        WHERE {where_all}
        GROUP BY 1, 2, 3
        ORDER BY week_start
        """)
        df_trend = pd.read_sql(trend_query, con=conn, params=params)
        if not df_trend.empty:
            df_trend["week_start"] = pd.to_datetime(df_trend["week_start"])

        # 2. Heatmap occupancy (all filters apply)
        wdays_query = text(f"""
        SELECT
            EXTRACT(HOUR FROM date_time)::int AS hour,
            CASE EXTRACT(ISODOW FROM date_only::date)::int
                WHEN 1 THEN 'Pondělí'
                WHEN 2 THEN 'Úterý'
                WHEN 3 THEN 'Středa'
                WHEN 4 THEN 'Čtvrtek'
                WHEN 5 THEN 'Pátek'
                WHEN 6 THEN 'Sobota'
                WHEN 7 THEN 'Neděle'
            END AS den_v_tydnu,
            COUNT(DISTINCT member_id) AS visit_count
        FROM public.fct_fieldgym_data
        WHERE {where_all}
        GROUP BY 1, 2
        """)
        df_wdays = pd.read_sql(wdays_query, con=conn, params=params)

        # 3. Activity share (date + tariff filter apply; activity filter highlights slice instead of collapsing to 100%)
        activities_query = text(f"""
        SELECT
            activity_type,
            COUNT(*) AS total_visits
        FROM public.fct_fieldgym_data
        WHERE {where_act_share}
        GROUP BY activity_type
        ORDER BY total_visits DESC
        """)
        df_activities = pd.read_sql(activities_query, con=conn, params=params)

        # 4. Tariff share (date + activity filter apply; tariff filter highlights slice instead of collapsing to 100%)
        tariffs_query = text(f"""
        SELECT
            tariff_type,
            COUNT(*) AS count
        FROM public.fct_fieldgym_data
        WHERE {where_tariff_share}
        GROUP BY tariff_type
        ORDER BY count DESC
        """)
        df_tariffs = pd.read_sql(tariffs_query, con=conn, params=params)

    return df_trend, df_wdays, df_activities, df_tariffs


@st.cache_data(ttl=600, show_spinner="Načítání výkonnosti aktivit...")
def load_activity_cards_data(selected_tariff: str):
    """Loads 6-month activity performance cards. Only tariff filter applies (date and activity filters do not)."""
    engine = get_engine()
    params: dict[str, object] = {}
    tariff_clause = ""
    if selected_tariff != "Vše":
        tariff_clause = " AND f.tariff_type = :tariff"
        params["tariff"] = selected_tariff

    with engine.connect() as conn:
        activity_sparklines_query = text(f"""
        WITH bounds AS (
            SELECT MAX(date_only::date) AS max_date
            FROM public.fct_fieldgym_data
        )
        SELECT
            f.activity_type,
            25 - FLOOR((b.max_date - f.date_only::date) / 7.0)::int AS week_idx,
            COUNT(*) AS visits
        FROM public.fct_fieldgym_data f
        CROSS JOIN bounds b
        WHERE f.activity_type IS NOT NULL
          AND f.date_only::date > (b.max_date - 182)
          AND f.date_only::date <= b.max_date
          {tariff_clause}
        GROUP BY f.activity_type, 25 - FLOOR((b.max_date - f.date_only::date) / 7.0)::int
        ORDER BY f.activity_type, week_idx
        """)
        df_activity_sparklines = pd.read_sql(activity_sparklines_query, con=conn, params=params)

        activity_stats_query = text(f"""
        WITH bounds AS (
            SELECT MAX(date_only::date) AS max_date
            FROM public.fct_fieldgym_data
        ),
        recent AS (
            SELECT
                f.activity_type,
                f.date_only::date AS d,
                f.age,
                b.max_date
            FROM public.fct_fieldgym_data f
            CROSS JOIN bounds b
            WHERE f.activity_type IS NOT NULL
              AND f.date_only::date > (b.max_date - 182)
              AND f.date_only::date <= b.max_date
              {tariff_clause}
        )
        SELECT
            activity_type,
            COUNT(*) AS visits_6m,
            COUNT(*) FILTER (WHERE d <= max_date - 91) AS visits_prev_3m,
            COUNT(*) FILTER (WHERE d > max_date - 91) AS visits_last_3m,
            ROUND(PERCENTILE_CONT(0.25) WITHIN GROUP (ORDER BY age))::int AS age_p25,
            ROUND(PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY age))::int AS age_median,
            ROUND(PERCENTILE_CONT(0.75) WITHIN GROUP (ORDER BY age))::int AS age_p75
        FROM recent
        GROUP BY activity_type
        ORDER BY visits_6m DESC
        """)
        df_activity_stats = pd.read_sql(activity_stats_query, con=conn, params=params)

    return df_activity_sparklines, df_activity_stats


try:
    df_kpis, list_activities, list_tariffs, df_churn = load_static_data()
except Exception as e:
    st.error(f"❌ Chyba při načítání dat z databáze: {e}")
    st.stop()

kpi_row = df_kpis.iloc[0]
min_date = pd.to_datetime(kpi_row["min_date"]).date()
max_date = pd.to_datetime(kpi_row["max_date"]).date()

# KPIs
## Návštěvnost
visitors_last_30_days = int(kpi_row["visitors_last_30_days"] or 0)
visitors_last_60_30_days = int(kpi_row["visitors_last_60_30_days"] or 0)
visitors_delta_pct = (
    ((visitors_last_30_days - visitors_last_60_30_days) / visitors_last_60_30_days) * 100
    if visitors_last_60_30_days != 0
    else 0
)

## Včerejší návštěvnost
visitors_yesterday = int(kpi_row["visitors_yesterday"] or 0)
average_daily_visitors = float(kpi_row["average_daily_visitors"] or 0)
visitors_yesterday_delta_pct = (
    ((visitors_yesterday - average_daily_visitors) / average_daily_visitors) * 100
    if average_daily_visitors != 0
    else 0
)

## Aktuálně aktivní členové
members_active_currently = int(kpi_row["members_active_currently"] or 0)
members_active_last_month = visitors_last_30_days
members_delta_pct = (
    ((members_active_currently - members_active_last_month) / members_active_last_month) * 100
    if members_active_last_month != 0
    else 0
)

# CHARTS
# Official FieldGym.cz palette:
# --main-color-01: #27A6B0 (Turquoise)
# --main-color-02: #B3ECEE (Aqua Ice)
# --main-color-03: #12323A (Deep Petrol)
# Body text: #234C56, Light tint: #EFFCFC
CHART_FONT = dict(family="Inter, system-ui, -apple-system, sans-serif", size=13, color="#12323A")

# Distinct categorical palette anchored in FieldGym's brand colors (#12323A, #27A6B0)
# paired with high-contrast complementary hues so pie slices are immediately distinguishable
DISTINCT_CHART_PALETTE = [
    "#27A6B0",  # FieldGym Primary Turquoise (--main-color-01)
    "#12323A",  # FieldGym Deep Petrol (--main-color-03)
    "#F59E0B",  # Warm Amber Gold
    "#E05A47",  # Terracotta Coral
    "#4F46E5",  # Royal Indigo
    "#10B981",  # Vibrant Emerald
    "#8B5CF6",  # Vivid Violet
    "#7FDDE1",  # FieldGym Bright Cyan
]
DAYS_ORDER_TOP_DOWN = ["Pondělí", "Úterý", "Středa", "Čtvrtek", "Pátek", "Sobota", "Neděle"]
MUTED_SLICE_PALETTE = [
    "#CBD5E1",
    "#DCE6EE",
    "#94A3B8",
    "#E2E8F0",
    "#B6C4D1",
    "#D1DCE5",
    "#A8B9C8",
]


def build_filter_bar_html(label: str, pills: list[tuple[str, str]]) -> str:
    """Render a compact FieldGym filter badge bar. Variant: 'default', 'active', 'highlight', 'muted'."""
    pills_html = "".join(
        f'<span class="filter-pill filter-pill-{variant}">{html.escape(text_val)}</span>'
        for text_val, variant in pills
    )
    return (
        f'<div class="filter-bar">'
        f'<span class="filter-bar-label">{html.escape(label)}</span>'
        f'{pills_html}'
        f'</div>'
    )


def build_trend_chart(df_trend_data: pd.DataFrame):
    chart = px.line(
        df_trend_data,
        x='week_start',
        y='number_of_unique_visitors',
        custom_data=['week'],
        labels={'week_start': 'Týden', 'number_of_unique_visitors': 'Počet návštěvníků'},
        template="plotly_white",
    )
    chart.update_traces(
        line=dict(color="#27A6B0", width=3),
        mode="lines+markers",
        marker=dict(size=6, color="#12323A", line=dict(color="#FFFFFF", width=1.5)),
        fill="tozeroy",
        fillcolor="rgba(39, 166, 176, 0.12)",
        hovertemplate="<b>Týden:</b> %{customdata[0]}<br><b>Začátek týdne:</b> %{x|%d.%m.%Y}<br><b>Počet návštěvníků:</b> %{y:,}<extra></extra>",
    )
    chart.update_layout(
        font=CHART_FONT,
        plot_bgcolor="#FFFFFF",
        paper_bgcolor="#FFFFFF",
        margin=dict(l=10, r=10, t=20, b=10),
        hovermode="x unified",
        hoverlabel=dict(bgcolor="#12323A", font_size=13, font_color="#FFFFFF"),
        xaxis=dict(
            title=dict(text="Datum", font=dict(color="#12323A", size=13)),
            tickfont=dict(color="#234C56", size=12),
            tickformat="%m.%Y",
            hoverformat="%d.%m.%Y",
            showgrid=False,
            linecolor="#B3ECEE",
        ),
        yaxis=dict(
            title=dict(text="Počet návštěvníků", font=dict(color="#12323A", size=13)),
            tickfont=dict(color="#234C56", size=12),
            gridcolor="#EFFCFC",
            zeroline=False,
        ),
    )
    return chart


def build_occupancy_chart(df_wdays_data: pd.DataFrame):
    chart = px.density_heatmap(
        df_wdays_data,
        x='hour',
        y='den_v_tydnu',
        z='visit_count',
        histfunc='sum',
        category_orders={'den_v_tydnu': DAYS_ORDER_TOP_DOWN},
        color_continuous_scale=['#EFFCFC', '#B3ECEE', '#27A6B0', '#234C56', '#12323A'],
        labels={'hour': 'Hodina', 'den_v_tydnu': 'Den v týdnu', 'visit_count': 'Počet návštěv'},
        template="plotly_white",
    )
    chart.update_traces(
        autobinx=False,
        xbins=dict(size=3),
        xgap=2,
        ygap=2,
        hovertemplate="<b>Den:</b> %{y}<br><b>Hodina:</b> %{x}:00<br><b>Návštěvy:</b> %{z:,}<extra></extra>",
    )
    chart.update_layout(
        font=CHART_FONT,
        plot_bgcolor="#FFFFFF",
        paper_bgcolor="#FFFFFF",
        margin=dict(l=10, r=10, t=20, b=10),
        hoverlabel=dict(bgcolor="#12323A", font_size=13, font_color="#FFFFFF"),
        xaxis=dict(
            title=dict(text="Hodina", font=dict(color="#12323A", size=13)),
            tickfont=dict(color="#234C56", size=12),
            dtick=3,
        ),
        yaxis=dict(
            title=dict(text="Den v týdnu", font=dict(color="#12323A", size=13)),
            tickfont=dict(color="#234C56", size=12),
            categoryorder="array",
            categoryarray=list(reversed(DAYS_ORDER_TOP_DOWN)),
        ),
        coloraxis_colorbar=dict(
            title=dict(text="Návštěvy", font=dict(color="#12323A", size=13)),
            tickfont=dict(color="#234C56", size=12),
        ),
    )
    return chart


def build_share_donut_chart(
    df_share: pd.DataFrame,
    name_col: str,
    value_col: str,
    title: str,
    hover_metric_label: str,
    highlighted_value: str,
):
    df_sorted = df_share.sort_values(by=value_col, ascending=False).reset_index(drop=True)
    categories = df_sorted[name_col].astype(str).tolist()
    is_highlighted = highlighted_value != "Vše" and highlighted_value in categories

    if is_highlighted:
        color_map: dict[str, str] = {}
        muted_idx = 0
        for cat in categories:
            if cat == highlighted_value:
                color_map[cat] = "#27A6B0"
            else:
                color_map[cat] = MUTED_SLICE_PALETTE[muted_idx % len(MUTED_SLICE_PALETTE)]
                muted_idx += 1

        chart = px.pie(
            df_sorted,
            names=name_col,
            values=value_col,
            title=title,
            hole=0.45,
            color=name_col,
            color_discrete_map=color_map,
            template="plotly_white",
        )
        pulls = [0.10 if cat == highlighted_value else 0.0 for cat in categories]
        text_colors = ["#FFFFFF" if cat == highlighted_value else "#12323A" for cat in categories]
        chart.update_traces(
            sort=False,
            pull=pulls,
            textinfo="percent",
            textfont=dict(size=13, color=text_colors),
            marker=dict(line=dict(color="#FFFFFF", width=2.5)),
            hovertemplate=f"<b>%{{label}}</b><br>{hover_metric_label}: %{{value:,}} (%{{percent}})<extra></extra>",
        )
    else:
        chart = px.pie(
            df_sorted,
            names=name_col,
            values=value_col,
            title=title,
            hole=0.45,
            color_discrete_sequence=DISTINCT_CHART_PALETTE,
            template="plotly_white",
        )
        chart.update_traces(
            sort=False,
            textinfo="percent",
            textfont=dict(size=13, color="#FFFFFF"),
            marker=dict(line=dict(color="#FFFFFF", width=2.5)),
            hovertemplate=f"<b>%{{label}}</b><br>{hover_metric_label}: %{{value:,}} (%{{percent}})<extra></extra>",
        )

    chart.update_layout(
        font=CHART_FONT,
        plot_bgcolor="#FFFFFF",
        paper_bgcolor="#FFFFFF",
        title=dict(text=title, font=dict(family="Oswald, sans-serif", size=18, color="#12323A")),
        margin=dict(l=20, r=20, t=55, b=85),
        hoverlabel=dict(bgcolor="#12323A", font_size=13, font_color="#FFFFFF"),
        legend=dict(
            orientation="h",
            yanchor="top",
            y=-0.08,
            xanchor="center",
            x=0.5,
            font=dict(color="#12323A", size=13),
            bgcolor="rgba(255, 255, 255, 0.95)",
        ),
    )
    return chart

# OFFICIAL FIELDGYM.CZ SVG LOGO
FIELDGYM_LOGO_SVG = (
    '<div class="fg-logo-wrap">'
    '<svg class="fg-logo-mark" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 44 60">'
    '<path d="M0,17.1V0h44v8.7h-22c-10.9,0-16.3,1.3-22,8.4Z"/>'
    '<path d="M44,23.4v-8.7h-22C9.4,14.8,0,24.9,0,36.3v3.9h8.8v-4.4c.3-6.9,6.1-12.4,13.2-12.4,0,0,22,0,22,0Z"/>'
    '<path d="M22,60h1.3c11.9-.7,20.7-10.4,20.7-21.6v-8.7h-22v8.7h13.2c0,7.2-5.9,13-13.2,13v8.6Z"/>'
    '</svg>'
    '<svg class="fg-logo-wordmark" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 124 60">'
    '<path d="M14.7,22.1h4v16h-4s0-16,0-16Z"/><path d="M35.3,22.1h4v12.4h7.3v3.6h-11.3v-16Z"/>'
    '<path d="M49.7,38.1v-16h6.1c2.4,0,4.3.7,5.7,2.2,1.4,1.4,2.1,3.4,2.1,5.8s-.7,4.4-2.1,5.8c-1.4,1.4-3.3,2.2-5.7,2.2h-6.1ZM53.7,34.6h3c.3,0,.7-.2,1-.4.4-.2.7-.5.9-.8s.4-.8.6-1.3.2-1.2.2-1.9,0-1.4-.2-1.9-.4-1-.6-1.3-.5-.6-.9-.8c-.4-.2-.7-.3-1-.4h-3v8.9h0Z"/>'
    '<path d="M11.7,22.1H0v16h4v-6h4v-3.3h-4v-3.2h7.6v-3.6h0Z"/><path d="M21.7,22.1v3.5h10.6v-3.5h-10.6Z"/><path d="M21.7,28.5v3.3h7.1v-3.3h-7.1Z"/><path d="M21.7,34.6v3.5h10.6v-3.5h-10.6Z"/>'
    '<path d="M82.5,29.4h6.7v8.3h-3v-1.5c-1.1,1.2-2.6,1.9-4.6,1.9s-2-.2-2.8-.5c-.9-.4-1.6-.9-2.3-1.5-.7-.7-1.2-1.5-1.5-2.5-.4-1-.6-2.1-.6-3.3s.3-3,.9-4.2c.6-1.2,1.5-2.2,2.7-2.9,1.1-.7,2.5-1,4-1s3.4.5,4.7,1.4c1.3,1,2,2.3,2.3,3.9h-3.9c-.2-.6-.6-1.1-1.1-1.5-.6-.3-1.2-.5-1.9-.5s-.9,0-1.4.3c-.4.2-.8.4-1.2.8s-.7.9-.9,1.5-.3,1.3-.3,2.2c0,1.5.3,2.6,1,3.5.7.8,1.6,1.2,2.8,1.2s1.6-.2,2.2-.6c.6-.4,1.1-1,1.4-1.8h-3.1v-3h0v-.2h0Z"/>'
    '<path d="M110.8,27.5v10.5h-3.8v-15.3h5.3l3.2,10.9,3.2-10.9h5.3v15.3h-3.8v-10.5l-3,10.5h-3.4l-3-10.5h0Z"/>'
    '<path d="M104.5,22.7h-4.2l-3.1,6-3.1-5.8v-.3h-4s.2.4.4.7l5,8.9-2.9,5.7h4.2l7.8-15.3h-.1Z"/>'
    '</svg>'
    '</div>'
)

# FORMATTING (Official fieldgym.cz theme: #27A6B0, #B3ECEE, #12323A, #234C56, #EFFCFC)
st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Oswald:wght@500;600;700&display=swap');

    :root {
        --main-color-01: #27A6B0;
        --main-color-02: #B3ECEE;
        --main-color-03: #12323A;
        --body-text: #234C56;
        --surface-tint: #EFFCFC;
    }

    html, body, .stApp {
        background-color: #FFFFFF !important;
        font-family: 'Inter', system-ui, -apple-system, sans-serif;
        color: #234C56;
    }

    /* Top header bar */
    header[data-testid="stHeader"] {
        background-color: #FFFFFF !important;
    }

    .block-container {
        padding-top: 2rem !important;
        padding-bottom: 3rem !important;
        max-width: 1280px !important;
    }

    /* FieldGym SVG Logo styling */
    .fg-logo-wrap {
        display: inline-flex;
        align-items: center;
        gap: 10px;
    }
    .fg-logo-mark {
        height: 44px;
        width: auto;
        fill: #27A6B0;
    }
    .fg-logo-wordmark {
        height: 44px;
        width: auto;
        fill: #12323A;
    }

    /* Hero header with logo */
    .fg-hero-header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        padding: 1.25rem 1.75rem;
        margin-bottom: 1.5rem;
        background: linear-gradient(135deg, #12323A 0%, #234C56 100%);
        border-radius: 14px;
        border-bottom: 4px solid #27A6B0;
        box-shadow: 0 4px 14px rgba(18, 50, 58, 0.12);
    }
    .fg-hero-left {
        display: flex;
        align-items: center;
        gap: 1.25rem;
    }
    .fg-hero-header .fg-logo-mark {
        height: 52px;
        fill: #B3ECEE;
    }
    .fg-hero-header .fg-logo-wordmark {
        height: 52px;
        fill: #FFFFFF;
    }
    .fg-hero-divider {
        width: 2px;
        height: 42px;
        background-color: #27A6B0;
        opacity: 0.7;
    }
    .fg-hero-title {
        font-family: 'Oswald', sans-serif !important;
        font-size: 1.85rem !important;
        font-weight: 700 !important;
        color: #FFFFFF !important;
        margin: 0 !important;
        letter-spacing: 0.02em;
        text-transform: uppercase;
    }
    .fg-hero-subtitle {
        color: #B3ECEE !important;
        font-size: 0.9rem !important;
        margin: 0.15rem 0 0 0 !important;
    }

    /* Sidebar styling */
    [data-testid="stSidebar"] {
        background-color: #FFFFFF !important;
        border-right: 2px solid #B3ECEE !important;
    }

    [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p,
    [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] h1,
    [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] h2,
    [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] h3,
    [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] h4,
    [data-testid="stSidebar"] label,
    [data-testid="stSidebar"] span {
        color: #12323A !important;
    }

    /* Sidebar Filters (Selectbox, Dropdowns, Sliders) */
    [data-testid="stSidebar"] [data-baseweb="select"] > div {
        background-color: #EFFCFC !important;
        border: 1px solid #27A6B0 !important;
        border-radius: 8px !important;
        color: #12323A !important;
    }
    [data-testid="stSidebar"] [data-baseweb="select"] * {
        color: #12323A !important;
    }
    [data-testid="stSidebar"] [data-baseweb="select"] svg {
        fill: #27A6B0 !important;
    }

    /* Dropdown popover menu */
    [data-baseweb="popover"],
    [data-baseweb="menu"],
    ul[role="listbox"] {
        background-color: #FFFFFF !important;
        border: 1px solid #27A6B0 !important;
        border-radius: 8px !important;
    }
    li[role="option"] {
        background-color: #FFFFFF !important;
        color: #12323A !important;
    }
    li[role="option"]:hover,
    li[role="option"][aria-selected="true"] {
        background-color: #EFFCFC !important;
        color: #27A6B0 !important;
        font-weight: 600 !important;
    }

    /* Sidebar navigation links */
    .sidebar-nav {
        display: flex;
        flex-direction: column;
        gap: 0.35rem;
        margin-top: 0.75rem;
        margin-bottom: 1.5rem;
    }
    .sidebar-nav a {
        text-decoration: none !important;
        color: #234C56 !important;
        padding: 0.55rem 0.75rem;
        border-radius: 8px;
        font-size: 0.92rem;
        font-weight: 500;
        transition: all 0.15s ease;
        display: flex;
        align-items: center;
        gap: 0.5rem;
        border-left: 3px solid transparent;
    }
    .sidebar-nav a:hover {
        background-color: #EFFCFC;
        color: #27A6B0 !important;
        border-left: 3px solid #27A6B0;
    }

    /* Headings & text (Oswald font like fieldgym.cz) */
    h1, h2, h3 {
        font-family: 'Oswald', sans-serif !important;
        color: #27A6B0 !important;
        letter-spacing: 0.01em;
    }

    .section-desc {
        color: #234C56 !important;
        font-size: 0.95rem;
        line-height: 1.55;
        margin-top: -0.25rem;
        margin-bottom: 1rem;
        background-color: #EFFCFC;
        border-left: 4px solid #27A6B0;
        padding: 0.7rem 1rem;
        border-radius: 0 8px 8px 0;
    }

    .chart-caption {
        color: #234C56 !important;
        font-size: 0.88rem;
        line-height: 1.45;
        margin-top: 0.35rem;
        margin-bottom: 0.25rem;
        padding: 0.45rem 0.75rem;
        background-color: #F8FAFC;
        border-radius: 6px;
        border: 1px solid #E2E8F0;
    }

    /* KPI Metric Cards */
    [data-testid="stMetric"] {
        background-color: #FFFFFF;
        border: 1px solid #B3ECEE;
        border-top: 4px solid #27A6B0;
        border-radius: 12px;
        padding: 1.25rem 1.5rem !important;
        box-shadow: 0 2px 8px rgba(18, 50, 58, 0.06);
        transition: transform 0.15s ease, box-shadow 0.15s ease;
    }
    [data-testid="stMetric"]:hover {
        transform: translateY(-2px);
        box-shadow: 0 6px 16px rgba(39, 166, 176, 0.14);
    }

    [data-testid="stMetricLabel"] p {
        color: #234C56 !important;
        font-weight: 600 !important;
        font-size: 0.92rem !important;
    }

    [data-testid="stMetricValue"] div {
        font-family: 'Oswald', sans-serif !important;
        color: #12323A !important;
        font-weight: 700 !important;
        font-size: 2.2rem !important;
    }

    /* High-contrast KPI Delta badge (Positive = Green, Negative = Red) */
    [data-testid="stMetricDelta"] {
        padding: 5px 12px !important;
        border-radius: 999px !important;
        display: inline-flex !important;
        align-items: center !important;
        width: fit-content !important;
        background-color: #EFFCFC !important;
        color: #12323A !important;
        border: 1px solid #B3ECEE !important;
        font-weight: 600 !important;
        font-size: 0.82rem !important;
        margin-top: 0.45rem !important;
    }

    /* Positive delta (up arrow) -> Deep emerald green on soft mint badge */
    [data-testid="stMetricDelta"]:has([data-testid="stMetricDeltaIcon-Up"], svg path[d*="M4"], svg path[d*="m4"]) {
        background-color: #D1FAE5 !important;
        color: #065F46 !important;
        border: 1px solid #6EE7B7 !important;
    }

    /* Negative delta (down arrow) -> Deep crimson red on soft rose badge */
    [data-testid="stMetricDelta"]:has([data-testid="stMetricDeltaIcon-Down"], svg path[d*="M20"], svg path[d*="m20"]) {
        background-color: #FEE2E2 !important;
        color: #991B1B !important;
        border: 1px solid #FCA5A5 !important;
    }

    [data-testid="stMetricDelta"] div,
    [data-testid="stMetricDelta"] span {
        color: inherit !important;
    }

    [data-testid="stMetricDelta"] svg {
        fill: currentColor !important;
        color: inherit !important;
    }

    /* Styled Churn Table */
    .churn-table-wrapper {
        max-height: 440px;
        overflow-y: auto;
        border: 1px solid #B3ECEE;
        border-radius: 12px;
        box-shadow: 0 2px 6px rgba(18, 50, 58, 0.05);
    }
    .churn-table {
        width: 100%;
        border-collapse: collapse;
        font-size: 0.92rem;
        background-color: #FFFFFF;
        color: #234C56;
    }
    .churn-table thead th {
        position: sticky;
        top: 0;
        font-family: 'Oswald', sans-serif;
        letter-spacing: 0.03em;
        background-color: #12323A;
        color: #B3ECEE !important;
        font-weight: 600;
        text-align: center;
        padding: 0.85rem 1rem;
        border-bottom: 2px solid #27A6B0;
        z-index: 1;
    }
    .churn-table tbody tr {
        border-bottom: 1px solid #E2E8F0;
        transition: background-color 0.12s ease;
    }
    .churn-table tbody tr:nth-child(even) {
        background-color: #F8FAFC;
    }
    .churn-table tbody tr:hover {
        background-color: #EFFCFC;
    }
    .churn-table td {
        padding: 0.75rem 1rem;
        text-align: center;
        color: #12323A;
    }
    .churn-badge {
        display: inline-block;
        padding: 0.25rem 0.65rem;
        border-radius: 999px;
        font-weight: 600;
        font-size: 0.82rem;
        background-color: #EFFCFC;
        color: #12323A;
        border: 1px solid #27A6B0;
    }

    /* Activity Performance Cards */
    .activity-cards-grid {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 1.15rem;
        margin-top: 0.25rem;
    }
    @media (max-width: 820px) {
        .activity-cards-grid {
            grid-template-columns: 1fr;
        }
    }
    .activity-card {
        background-color: #FFFFFF;
        border: 1px solid #B3ECEE;
        border-top: 4px solid #27A6B0;
        border-radius: 14px;
        box-shadow: 0 2px 8px rgba(18, 50, 58, 0.06);
        display: flex;
        flex-direction: column;
        justify-content: space-between;
        overflow: hidden;
        transition: transform 0.15s ease, box-shadow 0.15s ease;
    }
    .activity-card:hover {
        transform: translateY(-2px);
        box-shadow: 0 6px 16px rgba(39, 166, 176, 0.14);
    }
    .activity-card-main {
        padding: 1.1rem 1.35rem 1rem 1.35rem;
    }
    .activity-card-header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 0.75rem;
        margin-bottom: 0.85rem;
    }
    .activity-card-title {
        font-family: 'Oswald', sans-serif;
        font-size: 1.35rem;
        font-weight: 700;
        color: #12323A;
        letter-spacing: 0.01em;
        display: inline-flex;
        align-items: center;
        gap: 0.45rem;
    }
    .activity-card-visits {
        font-size: 0.78rem;
        font-weight: 600;
        color: #234C56;
        background-color: #F8FAFC;
        border: 1px solid #E2E8F0;
        border-radius: 999px;
        padding: 0.2rem 0.65rem;
        white-space: nowrap;
    }
    .activity-card-body {
        display: grid;
        grid-template-columns: 1.35fr 1fr;
        gap: 1.15rem;
        align-items: stretch;
    }
    @media (max-width: 520px) {
        .activity-card-body {
            grid-template-columns: 1fr;
        }
    }
    .activity-col-label {
        font-size: 0.84rem;
        font-weight: 600;
        color: #234C56;
        margin-bottom: 0.45rem;
    }
    .activity-sparkline-wrap {
        width: 100%;
        margin-bottom: 0.55rem;
    }
    .activity-sparkline-wrap svg {
        width: 100%;
        height: auto;
        max-height: 68px;
        display: block;
        overflow: visible;
    }
    .activity-trend-row {
        display: flex;
        flex-direction: column;
        align-items: flex-start;
        gap: 0.25rem;
    }
    .activity-delta-pill {
        display: inline-flex;
        align-items: center;
        gap: 0.3rem;
        padding: 0.22rem 0.7rem;
        border-radius: 999px;
        font-family: 'Oswald', sans-serif;
        font-size: 1.15rem;
        font-weight: 700;
        line-height: 1.25;
        letter-spacing: 0.01em;
    }
    .activity-delta-pos {
        background-color: #D1FAE5;
        color: #065F46;
        border: 1px solid #6EE7B7;
    }
    .activity-delta-neg {
        background-color: #FEE2E2;
        color: #991B1B;
        border: 1px solid #FCA5A5;
    }
    .activity-gym-avg {
        font-size: 0.8rem;
        color: #475569;
    }
    .activity-target-col {
        border-left: 1px solid #E2E8F0;
        padding-left: 1.15rem;
        display: flex;
        flex-direction: column;
        justify-content: space-between;
    }
    @media (max-width: 520px) {
        .activity-target-col {
            border-left: none;
            border-top: 1px solid #E2E8F0;
            padding-left: 0;
            padding-top: 0.85rem;
        }
    }
    .activity-age-box {
        display: flex;
        flex-direction: column;
        justify-content: center;
        flex: 1;
        padding: 0.35rem 0;
    }
    .activity-age-value {
        font-family: 'Oswald', sans-serif;
        font-size: 1.9rem;
        font-weight: 700;
        color: #12323A;
        line-height: 1.15;
    }
    .activity-age-sub {
        font-size: 0.78rem;
        color: #475569;
        margin-top: 0.3rem;
    }
    .activity-card-footer {
        background-color: #EFFCFC;
        border-top: 1px solid #B3ECEE;
        padding: 0.68rem 1.35rem;
        font-size: 0.86rem;
        line-height: 1.45;
        color: #12323A;
    }
    .activity-card-footer b {
        color: #27A6B0;
    }

    /* Filter Status Badges inside Visualizations */
    .filter-bar {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 0.45rem;
        margin-bottom: 0.75rem;
        padding: 0.5rem 0.75rem;
        background-color: #F8FAFC;
        border: 1px solid #E2E8F0;
        border-radius: 8px;
        font-size: 0.82rem;
    }
    .filter-bar-label {
        font-weight: 700;
        color: #12323A;
        margin-right: 0.15rem;
    }
    .filter-pill {
        display: inline-flex;
        align-items: center;
        padding: 0.18rem 0.6rem;
        border-radius: 999px;
        font-size: 0.8rem;
        font-weight: 500;
        line-height: 1.35;
    }
    .filter-pill-default {
        background-color: #FFFFFF;
        color: #234C56;
        border: 1px solid #CBD5E1;
    }
    .filter-pill-active {
        background-color: #EFFCFC;
        color: #12323A;
        border: 1px solid #27A6B0;
        font-weight: 600;
    }
    .filter-pill-highlight {
        background-color: #12323A;
        color: #B3ECEE;
        border: 1px solid #27A6B0;
        font-weight: 600;
    }
    .filter-pill-muted {
        background-color: #F1F5F9;
        color: #64748B;
        border: 1px dashed #CBD5E1;
    }
    .share-highlight-callout {
        margin-top: 0.45rem;
        margin-bottom: 0.2rem;
        padding: 0.5rem 0.8rem;
        background-color: #EFFCFC;
        border-left: 4px solid #27A6B0;
        border-radius: 0 6px 6px 0;
        font-size: 0.86rem;
        color: #12323A;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

# SIDEBAR
with st.sidebar:
    st.markdown(FIELDGYM_LOGO_SVG, unsafe_allow_html=True)
    st.caption("24/7 Fitness • Datová platforma")

    st.markdown(
        """
        <div class="sidebar-nav">
            <a href="#prehled-kpi">📊 Přehled KPI</a>
            <a href="#aktualni-trend">📈 Aktuální trend</a>
            <a href="#vytizenost-v-case">🕒 Vytíženost v čase</a>
            <a href="#podil-tarifu-a-aktivit">🎯 Tarify a aktivity</a>
            <a href="#vykonnost-aktivit">🏋️ Výkonnost aktivit</a>
            <a href="#tabulka-churnu">⚠️ Riziko odchodu (Churn)</a>
        </div>
        """,
        unsafe_allow_html=True,
    )

    st.divider()
    st.markdown("#### 🔍 Filtry dat")
    selected_dates = st.slider(
        "Období pro filtrování",
        value=(min_date, max_date),
        min_value=min_date,
        max_value=max_date,
        format="DD.MM.YYYY",
    )
    activity_type = st.selectbox("Aktivita", list_activities)
    tariff_type = st.selectbox("Tarif", list_tariffs)
    st.caption("ℹ️ Rozsah filtrů je u každé sekce přehledně označen.")

# LOAD FILTERED DATA BASED ON SIDEBAR SELECTIONS
start_date, end_date = selected_dates
date_is_filtered = (start_date != min_date) or (end_date != max_date)
activity_is_filtered = activity_type != "Vše"
tariff_is_filtered = tariff_type != "Vše"
date_range_str = f"{start_date.strftime('%d.%m.%Y')} – {end_date.strftime('%d.%m.%Y')}"

try:
    df_trend, df_wdays, df_activities, df_tariffs = load_filtered_charts_data(
        start_date,
        end_date,
        activity_type,
        tariff_type,
    )
    df_activity_sparklines, df_activity_stats = load_activity_cards_data(tariff_type)
except Exception as e:
    st.error(f"❌ Chyba při načítání filtrovaných dat z databáze: {e}")
    st.stop()

# HEADER & OVERVIEW
st.markdown('<div id="prehled-kpi"></div>', unsafe_allow_html=True)
st.markdown(
    f'<div class="fg-hero-header">'
    f'<div class="fg-hero-left">'
    f'{FIELDGYM_LOGO_SVG}'
    f'<div class="fg-hero-divider"></div>'
    f'<div>'
    f'<div class="fg-hero-title">Datová platforma FieldGym</div>'
    f'<div class="fg-hero-subtitle">Přehled návštěvnosti, vytíženosti, tarifů a retence členů</div>'
    f'</div>'
    f'</div>'
    f'</div>',
    unsafe_allow_html=True,
)
st.markdown(
    '<p class="section-desc"><b>Přehled klíčových ukazatelů (KPI):</b> Karty níže shrnují aktuální kondici fitka – počet unikátních návštěvníků za posledních 30 dní v porovnání s předchozím třicetidenním obdobím, včerejší návštěvnost vůči dlouhodobému dennímu průměru a celkový počet aktivních členů oproti minulému měsíci.</p>',
    unsafe_allow_html=True,
)
st.markdown(
    build_filter_bar_html(
        "Filtry:",
        [("Žádné filtry se zde nepoužívají (celkový přehled fitka)", "muted")],
    ),
    unsafe_allow_html=True,
)

col1, col2, col3 = st.columns(3, gap="medium")

with col1:
    st.metric(
        label="Návštěvnost (posledních 30 dní)",
        value=f"{visitors_last_30_days:,}",
        delta=f"{visitors_delta_pct:+.1f} % vs předchozích 30 dní",
        border=False,
    )

with col2:
    st.metric(
        label="Včerejší návštěvnost",
        value=f"{visitors_yesterday:,}",
        delta=f"{visitors_yesterday_delta_pct:+.1f} % vs denní průměr",
        delta_color="normal",
        border=False,
    )

with col3:
    st.metric(
        label="Aktivní členové celkem",
        value=f"{members_active_currently:,}",
        delta=f"{members_delta_pct:+.1f} % vs předchozí měsíc",
        border=False,
    )

st.write("")

# SECTION: TREND
st.markdown('<div id="aktualni-trend"></div>', unsafe_allow_html=True)
st.subheader('📈 Aktuální trend návštěvnosti', divider='gray')
st.markdown(
    '<p class="section-desc"><b>Co graf ukazuje:</b> Spojnicový graf zobrazuje vývoj týdenního počtu unikátních návštěvníků v čase. Pomáhá odhalit sezónní výkyvy, dlouhodobý růst či pokles zájmu. Po najetí myší na křivku se zobrazí konkrétní číslo týdne, datum začátku týdne a přesný počet návštěvníků.</p>',
    unsafe_allow_html=True,
)
all_filters_bar = build_filter_bar_html(
    "Aplikované filtry:",
    [
        (f"📅 Období: {date_range_str}", "active" if date_is_filtered else "default"),
        (f"🏋️ Aktivita: {activity_type}", "active" if activity_is_filtered else "default"),
        (f"💳 Tarif: {tariff_type}", "active" if tariff_is_filtered else "default"),
    ],
)
with st.container(border=True):
    st.markdown(all_filters_bar, unsafe_allow_html=True)
    if df_trend.empty:
        st.info("Pro zvolenou kombinaci filtrů nejsou k dispozici žádná data.")
    else:
        st.plotly_chart(build_trend_chart(df_trend), use_container_width=True, theme=None)

st.write("")

# SECTION: OCCUPANCY
st.markdown('<div id="vytizenost-v-case"></div>', unsafe_allow_html=True)
st.subheader('🕒 Vytíženost v čase', divider='gray')
st.markdown(
    '<p class="section-desc"><b>Co graf ukazuje:</b> Teplotní mapa (heatmapa) znázorňuje rozložení návštěv podle dne v týdnu (Pondělí–Neděle) a denní hodiny. Tmavě petrolejová pole označují nejvytíženější časy (špičky), zatímco světlá pole ukazují klidnější hodiny s volnou kapacitou.</p>',
    unsafe_allow_html=True,
)
with st.container(border=True):
    st.markdown(all_filters_bar, unsafe_allow_html=True)
    if df_wdays.empty:
        st.info("Pro zvolenou kombinaci filtrů nejsou k dispozici žádná data.")
    else:
        st.plotly_chart(build_occupancy_chart(df_wdays), use_container_width=True, theme=None)

st.write("")

# SECTION: TARIFFS & ACTIVITIES
st.markdown('<div id="podil-tarifu-a-aktivit"></div>', unsafe_allow_html=True)
st.subheader('🎯 Podíl tarifů a aktivit', divider='gray')
st.markdown(
    '<p class="section-desc"><b>Co grafy ukazují:</b> Dvojice prstencových grafů porovnává strukturu návštěv podle typu tréninkové aktivity a rozložení členských tarifů. Při zvolení konkrétní aktivity či tarifu v postranním panelu se vybraná kategorie v příslušném grafu <b>zvýrazní vůči celku</b>, abyste viděli její skutečný procentuální podíl namísto 100 %.</p>',
    unsafe_allow_html=True,
)

activities_filter_pills = [
    (f"📅 Období: {date_range_str}", "active" if date_is_filtered else "default"),
    (f"💳 Tarif: {tariff_type}", "active" if tariff_is_filtered else "default"),
    (
        f"🎯 Zvýrazněná aktivita: {activity_type} (podíl na celku)"
        if activity_is_filtered
        else "🏋️ Aktivita: Vše",
        "highlight" if activity_is_filtered else "default",
    ),
]
tariffs_filter_pills = [
    (f"📅 Období: {date_range_str}", "active" if date_is_filtered else "default"),
    (f"🏋️ Aktivita: {activity_type}", "active" if activity_is_filtered else "default"),
    (
        f"🎯 Zvýrazněný tarif: {tariff_type} (podíl na celku)"
        if tariff_is_filtered
        else "💳 Tarif: Vše",
        "highlight" if tariff_is_filtered else "default",
    ),
]

col1, col2 = st.columns(2, gap="medium")
with col1:
    with st.container(border=True):
        st.markdown(build_filter_bar_html("Aplikované filtry:", activities_filter_pills), unsafe_allow_html=True)
        if df_activities.empty:
            st.info("Pro zvolenou kombinaci filtrů nejsou k dispozici žádná data.")
        else:
            st.plotly_chart(
                build_share_donut_chart(
                    df_activities,
                    name_col="activity_type",
                    value_col="total_visits",
                    title="Podíl aktivit mezi členy",
                    hover_metric_label="Počet návštěv",
                    highlighted_value=activity_type,
                ),
                use_container_width=True,
                theme=None,
            )
            if activity_is_filtered:
                total_act_visits = int(df_activities["total_visits"].sum())
                sel_row = df_activities[df_activities["activity_type"] == activity_type]
                sel_visits = int(sel_row["total_visits"].iloc[0]) if not sel_row.empty else 0
                sel_pct = (sel_visits / total_act_visits * 100.0) if total_act_visits else 0.0
                sel_visits_str = f"{sel_visits:,}".replace(",", " ")
                total_act_str = f"{total_act_visits:,}".replace(",", " ")
                pct_str = f"{sel_pct:.1f} %".replace(".", ",")
                st.markdown(
                    f'<div class="share-highlight-callout">🎯 <b>Vybraná aktivita ({html.escape(activity_type)}):</b> '
                    f'tvoří <b>{pct_str}</b> všech návštěv v daném výběru ({sel_visits_str} z {total_act_str}).</div>',
                    unsafe_allow_html=True,
                )
        st.markdown(
            '<div class="chart-caption">💡 <b>Podíl aktivit:</b> Zobrazuje, které tréninkové zóny a lekce generují největší podíl celkových návštěv ve fitku.</div>',
            unsafe_allow_html=True,
        )
with col2:
    with st.container(border=True):
        st.markdown(build_filter_bar_html("Aplikované filtry:", tariffs_filter_pills), unsafe_allow_html=True)
        if df_tariffs.empty:
            st.info("Pro zvolenou kombinaci filtrů nejsou k dispozici žádná data.")
        else:
            st.plotly_chart(
                build_share_donut_chart(
                    df_tariffs,
                    name_col="tariff_type",
                    value_col="count",
                    title="Podíl tarifů mezi členy",
                    hover_metric_label="Počet návštěv",
                    highlighted_value=tariff_type,
                ),
                use_container_width=True,
                theme=None,
            )
            if tariff_is_filtered:
                total_tar_visits = int(df_tariffs["count"].sum())
                sel_row = df_tariffs[df_tariffs["tariff_type"] == tariff_type]
                sel_visits = int(sel_row["count"].iloc[0]) if not sel_row.empty else 0
                sel_pct = (sel_visits / total_tar_visits * 100.0) if total_tar_visits else 0.0
                sel_visits_str = f"{sel_visits:,}".replace(",", " ")
                total_tar_str = f"{total_tar_visits:,}".replace(",", " ")
                pct_str = f"{sel_pct:.1f} %".replace(".", ",")
                st.markdown(
                    f'<div class="share-highlight-callout">🎯 <b>Vybraný tarif ({html.escape(tariff_type)}):</b> '
                    f'tvoří <b>{pct_str}</b> všech návštěv v daném výběru ({sel_visits_str} z {total_tar_str}).</div>',
                    unsafe_allow_html=True,
                )
        st.markdown(
            '<div class="chart-caption">💡 <b>Podíl tarifů:</b> Ukazuje zastoupení jednotlivých typů členství a permanentek mezi návštěvníky fitka.</div>',
            unsafe_allow_html=True,
        )

st.write("")

# SECTION: ACTIVITY PERFORMANCE CARDS
st.markdown('<div id="vykonnost-aktivit"></div>', unsafe_allow_html=True)
st.subheader('🏋️ Výkonnost aktivit (posledních 6 měsíců)', divider='gray')
st.markdown(
    '<p class="section-desc"><b>Co karty ukazují:</b> Přehled každé z pěti hlavních aktivit fitka za posledních 6 měsíců. Vlevo vidíte týdenní trend popularity a procentuální růst či pokles (poslední 3 měsíce oproti předchozím 3 měsícům) ve srovnání s průměrem fitka, vpravo hlavní cílovou věkovou skupinu (jádro 50 % návštěvníků) a dole konkrétní marketingové doporučení.</p>',
    unsafe_allow_html=True,
)
st.markdown(
    build_filter_bar_html(
        "Aplikované filtry:",
        [
            (
                f"💳 Tarif: {tariff_type}" if tariff_is_filtered else "💳 Tarif: Vše (bez omezení)",
                "active" if tariff_is_filtered else "default",
            ),
            ("ℹ️ Filtry Období (vždy posl. 6 měs.) a Aktivita se zde nepoužívají", "muted"),
        ],
    ),
    unsafe_allow_html=True,
)

ACTIVITY_ICONS = {
    "Box": "🥊",
    "CrossFit": "🏋️",
    "Open Gym": "💪",
    "Kalistenika": "🤸",
    "MMA": "🥋",
}


def format_cz_pct(value: float) -> str:
    sign = "+" if value > 0 else ""
    return f"{sign}{value:.1f} %".replace(".", ",")


def build_sparkline_svg(values: list[int], is_positive: bool, grad_id: str) -> str:
    width, height = 280.0, 64.0
    pad_x, pad_top, pad_bottom = 6.0, 7.0, 7.0
    stroke_color = "#059669" if is_positive else "#DC2626"

    if not values:
        return f'<svg viewBox="0 0 {width:.0f} {height:.0f}" xmlns="http://www.w3.org/2000/svg"></svg>'

    if len(values) == 1:
        values = [values[0], values[0]]

    min_v = min(values)
    max_v = max(values)
    span = max(max_v - min_v, 1)
    plot_w = width - 2 * pad_x
    plot_h = height - pad_top - pad_bottom
    step_x = plot_w / (len(values) - 1)

    pts = []
    for i, v in enumerate(values):
        x = pad_x + i * step_x
        y = pad_top + plot_h * (1.0 - (v - min_v) / span)
        pts.append((x, y))

    line_points = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    baseline_y = height - pad_bottom
    area_points = f"{pts[0][0]:.1f},{baseline_y:.1f} {line_points} {pts[-1][0]:.1f},{baseline_y:.1f}"
    avg_val = sum(values) / len(values)
    avg_y = pad_top + plot_h * (1.0 - (avg_val - min_v) / span)
    last_x, last_y = pts[-1]

    return (
        f'<svg viewBox="0 0 {width:.0f} {height:.0f}" xmlns="http://www.w3.org/2000/svg">'
        f'<defs>'
        f'<linearGradient id="{grad_id}" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0%" stop-color="{stroke_color}" stop-opacity="0.22"/>'
        f'<stop offset="100%" stop-color="{stroke_color}" stop-opacity="0.01"/>'
        f'</linearGradient>'
        f'</defs>'
        f'<line x1="{pad_x:.1f}" y1="{avg_y:.1f}" x2="{width - pad_x:.1f}" y2="{avg_y:.1f}" '
        f'stroke="#CBD5E1" stroke-width="1" stroke-dasharray="3 3"/>'
        f'<polygon points="{area_points}" fill="url(#{grad_id})"/>'
        f'<polyline points="{line_points}" fill="none" stroke="{stroke_color}" '
        f'stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>'
        f'<circle cx="{last_x:.1f}" cy="{last_y:.1f}" r="3.8" fill="{stroke_color}" stroke="#FFFFFF" stroke-width="1.6"/>'
        f'</svg>'
    )


def build_activity_action_comment(growth_pct: float, gym_avg_pct: float, age_range: str) -> str:
    if growth_pct < 0:
        return f"pokles zájmu – spustit reaktivační promo pro věk {age_range} a prověřit rozvrh lekcí."
    if growth_pct >= gym_avg_pct + 1.5:
        return f"silný růst nad průměrem – cílit akviziční kampaně na {age_range} a zvážit posílení kapacity."
    if growth_pct >= gym_avg_pct:
        return f"stabilní růst – cílit kampaně na {age_range} a podpořit opakované návštěvy."
    return f"roste pomaleji než průměr fitka – podpořit viditelnost aktivity u skupiny {age_range}."


@st.cache_data(show_spinner=False)
def build_activity_cards_html(df_stats: pd.DataFrame, df_sparklines: pd.DataFrame) -> str:
    if df_stats.empty:
        return ""

    stats = df_stats.copy()
    stats["growth_pct"] = stats.apply(
        lambda r: ((r["visits_last_3m"] - r["visits_prev_3m"]) / r["visits_prev_3m"] * 100.0)
        if r["visits_prev_3m"]
        else 0.0,
        axis=1,
    )
    gym_avg_pct = float(stats["growth_pct"].mean())
    gym_avg_str = format_cz_pct(gym_avg_pct)

    spark_map: dict[str, list[int]] = {}
    if not df_sparklines.empty:
        for act, grp in df_sparklines.groupby("activity_type"):
            week_counts = dict(zip(grp["week_idx"].astype(int), grp["visits"].astype(int)))
            spark_map[str(act)] = [week_counts.get(w, 0) for w in range(26)]

    cards_html = []
    for idx, row in enumerate(stats.itertuples(index=False)):
        act_name = str(row.activity_type)
        icon = ACTIVITY_ICONS.get(act_name, "🔥")
        visits_6m_str = f"{int(row.visits_6m):,}".replace(",", " ")
        growth_pct = float(row.growth_pct)
        is_positive = growth_pct >= 0
        delta_cls = "activity-delta-pos" if is_positive else "activity-delta-neg"
        arrow = "▲" if is_positive else "▼"
        delta_str = format_cz_pct(growth_pct)

        if pd.notna(row.age_p25) and pd.notna(row.age_p75):
            age_range = f"{int(row.age_p25)}–{int(row.age_p75)} let"
            age_sub = f"jádro 50 % návštěvníků • medián {int(row.age_median)} let"
        else:
            age_range = "N/A"
            age_sub = "věková data nejsou k dispozici"

        spark_svg = build_sparkline_svg(spark_map.get(act_name, []), is_positive, f"fg-spark-{idx}")
        comment = build_activity_action_comment(growth_pct, gym_avg_pct, age_range)

        cards_html.append(
            f'<div class="activity-card">'
            f'<div class="activity-card-main">'
            f'<div class="activity-card-header">'
            f'<div class="activity-card-title">{html.escape(act_name)} <span>{icon}</span></div>'
            f'<div class="activity-card-visits">{visits_6m_str} návštěv / 6 měs.</div>'
            f'</div>'
            f'<div class="activity-card-body">'
            f'<div>'
            f'<div class="activity-col-label">Popularita (6 měsíců):</div>'
            f'<div class="activity-sparkline-wrap">{spark_svg}</div>'
            f'<div class="activity-trend-row">'
            f'<span class="activity-delta-pill {delta_cls}">{arrow} {delta_str}</span>'
            f'<span class="activity-gym-avg">(průměr fitka je {gym_avg_str})</span>'
            f'</div>'
            f'</div>'
            f'<div class="activity-target-col">'
            f'<div class="activity-col-label">Hlavní cílová skupina:</div>'
            f'<div class="activity-age-box">'
            f'<div class="activity-age-value">{html.escape(age_range)}</div>'
            f'<div class="activity-age-sub">{html.escape(age_sub)}</div>'
            f'</div>'
            f'</div>'
            f'</div>'
            f'</div>'
            f'<div class="activity-card-footer"><b>Doporučení:</b> {html.escape(comment)}</div>'
            f'</div>'
        )

    return f'<div class="activity-cards-grid">{"".join(cards_html)}</div>'


if df_activity_stats.empty:
    st.info("Pro zvolený tarif nejsou za posledních 6 měsíců k dispozici žádná data.")
else:
    st.markdown(
        build_activity_cards_html(df_activity_stats, df_activity_sparklines),
        unsafe_allow_html=True,
    )

st.write("")

# SECTION: CHURN TABLE
st.markdown('<div id="tabulka-churnu"></div>', unsafe_allow_html=True)
st.subheader('⚠️ Tabulka churnu (riziko odchodu)', divider='gray')
st.markdown(
    '<p class="section-desc"><b>Co tabulka ukazuje:</b> Přehled členů s rizikem odchodu (tzv. <i>churn</i>), kteří fitko delší dobu nenavštívili. Pro každého člena uvádí celkový počet historických návštěv, datum první a poslední návštěvy a počet dní od posledního vstupu – slouží jako podklad pro retenční oslovení.</p>',
    unsafe_allow_html=True,
)
st.markdown(
    build_filter_bar_html(
        "Filtry:",
        [("Žádné filtry se zde nepoužívají (celková databáze členů)", "muted")],
    ),
    unsafe_allow_html=True,
)

@st.cache_data(show_spinner=False)
def build_churn_table_html(df_churn_data: pd.DataFrame) -> str:
    cols = list(df_churn_data.columns)
    badge_idx = cols.index("Dny od poslední návštěvy") if "Dny od poslední návštěvy" in cols else -1
    headers_html = "".join(f"<th>{col}</th>" for col in cols)
    rows_html = [
        "<tr>"
        + "".join(
            f'<td><span class="churn-badge">{val} dní</span></td>' if i == badge_idx else f"<td>{val}</td>"
            for i, val in enumerate(row)
        )
        + "</tr>"
        for row in df_churn_data.itertuples(index=False, name=None)
    ]
    return f"""
<div class="churn-table-wrapper">
    <table class="churn-table">
        <thead>
            <tr>{headers_html}</tr>
        </thead>
        <tbody>
            {''.join(rows_html)}
        </tbody>
    </table>
</div>
"""


st.markdown(build_churn_table_html(df_churn), unsafe_allow_html=True)





