"""Минимальный веб-интерфейс: дашборд + чат с агентом и карточкой подтверждения.

streamlit run app.py
"""
import json
from datetime import date

import altair as alt
import pandas as pd
import streamlit as st

from visa_agent import tools
from visa_agent.agent import Agent, PendingConfirmation
from visa_agent.config import load_config
from visa_agent.data import COUNTRY_NAMES, COUNTRY_RU
from visa_agent.tools import Session, ru_date
from visa_agent.tracing import Collector, format_steps

st.set_page_config(page_title="Шенген-аналитика", page_icon="🛂", layout="wide")
cfg = load_config()


@st.cache_data
def load_frames():
    cases = pd.DataFrame(json.load(open(cfg["data"]["cases"], encoding="utf-8")))
    ec = pd.read_csv(cfg["data"]["ec_stats"])
    return cases, ec


cases_all, ec = load_frames()
tab_dash, tab_chat = st.tabs(["📊 Дашборд", "💬 Чат с агентом"])

# ------------------------------------------------------------------ дашборд
with tab_dash:
    st.header("Шенген для граждан РФ: сроки и отказы")
    years = sorted(cases_all.posted.str[:4].unique(), reverse=True)
    period = st.radio("Кейсы из чата за", years + ["все годы"], horizontal=True)
    cases = cases_all if period == "все годы" else cases_all[cases_all.posted.str.startswith(period)]
    st.caption(f"Сроки рассмотрения — отчёты #статистика из @schengen_chat ({period}; всего в базе "
               f"{cases_all.posted.min()} — {cases_all.posted.max()}). "
               "Отказы и мультивизы — статистика Еврокомиссии по консульствам в России за 2025 год.")
    ec_c = ec.groupby("schengen_state")[["applications", "issued", "refused", "multiple_entry_issued"]].sum()
    ec_c["Отказов, %"] = (100 * ec_c.refused / ec_c.applications).round(1)
    ec_c["Мультивиз, %"] = (100 * ec_c.multiple_entry_issued / ec_c.issued).round(1)
    proc = cases.dropna(subset=["processing_days"]).groupby("country").processing_days.agg(["median", "count"])
    rows = []
    for code, name in COUNTRY_NAMES.items():
        if name in ec_c.index:
            r = ec_c.loc[name]
            rows.append({"Страна": COUNTRY_RU[code], "Заявлений 2025": int(r.applications),
                         "Отказов, %": r["Отказов, %"], "Мультивиз, %": r["Мультивиз, %"],
                         "Медиана рассмотрения, дн.": proc.loc[code, "median"] if code in proc.index and proc.loc[code, "count"] >= 5 else None,
                         "Кейсов в чате": int(proc.loc[code, "count"]) if code in proc.index else 0})
    df = pd.DataFrame(rows).sort_values("Заявлений 2025", ascending=False)

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Заявлений из РФ, 2025", f"{int(ec.applications.sum()):,}".replace(",", " "))
    k2.metric("Доля отказов, 2025", f"{100 * ec.refused.sum() / ec.applications.sum():.1f}%")
    k3.metric("Кейсов из чата", len(cases))
    k4.metric("Медиана рассмотрения (все)", f"{cases.processing_days.median():.0f} дн.")

    def hbar(data, value_col, title):
        """Горизонтальные столбцы по убыванию. Простые имена полей: точки и запятые ломают Vega-Lite."""
        d = pd.DataFrame({"country": data["Страна"], "value": pd.to_numeric(data[value_col], errors="coerce")}).dropna()
        return (alt.Chart(d).mark_bar(color="#5b8def")
                .encode(x=alt.X("value:Q", title=title), y=alt.Y("country:N", sort="-x", title=None),
                        tooltip=[alt.Tooltip("country:N", title="Страна"), alt.Tooltip("value:Q", title=title)])
                .properties(height=alt.Step(34)))          # фиксированная высота строки — подписи не прячутся

    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Доля отказов, % (ЕК 2025)")
        st.altair_chart(hbar(df[df["Заявлений 2025"] > 1000], "Отказов, %", "Отказов, %"), width="stretch")
        st.caption("Страны с числом заявлений из РФ больше 1000.")
    with c2:
        st.subheader("Медиана рассмотрения, дней (чат)")
        st.altair_chart(hbar(df, "Медиана рассмотрения, дн.", "Дней"), width="stretch")
        st.caption("Только страны, где в чате не меньше 5 кейсов со сроком.")
    st.subheader("Сводная таблица")
    st.dataframe(df, hide_index=True, width="stretch")

    st.subheader("Кейсы из чата")
    f1, f2 = st.columns(2)
    sel_c = f1.selectbox("Страна", ["Все"] + sorted(cases.country.unique()), format_func=lambda c: COUNTRY_RU.get(c, c))
    sel_o = f2.selectbox("Решение", ["Все", "approved", "refused", "mixed"])
    view = cases if sel_c == "Все" else cases[cases.country == sel_c]
    view = view if sel_o == "Все" else view[view.outcome == sel_o]
    st.dataframe(view[["posted", "country", "city", "outcome", "submitted", "processing_days", "source", "excerpt"]],
                 hide_index=True, width="stretch",
                 column_config={"source": st.column_config.LinkColumn("Сообщение")})

# ------------------------------------------------------------------ чат
with tab_chat:
    st.caption(f"Провайдер: **{cfg['provider']}** ({cfg['models'][cfg['provider']]}) — меняется в config.yaml")
    with st.sidebar:
        st.subheader("Отладка: подмена сбоев")
        if st.session_state.pop("reset_fault", False):
            st.session_state.fault = "нет"              # сбой действует только на один вопрос
        fault = st.selectbox("Сбой для следующего вопроса", ["нет", "get_country_metrics: timeout ×1",
                                                              "get_country_metrics: timeout ×2"], key="fault")
        st.caption("После вопроса переключатель сам вернётся в «нет».")
    if "agent" not in st.session_state:
        st.session_state.trace = Collector(cfg)          # те же шаги, что в trace API: токены, время, ₽
        st.session_state.agent = Agent(cfg, Session(user_id="web_user", today=date.today()),
                                       trace=st.session_state.trace)
        st.session_state.history, st.session_state.pending = [], None
    agent = st.session_state.agent

    # Цвета сообщений: только CSS по ключу контейнера. Текст модели выводится обычным markdown, без HTML.
    st.markdown("""<style>
    [class*="st-key-msg-user"]  {background: rgba(59,130,246,0.14); border-left: 4px solid #3b82f6;
                                 border-radius: 10px; padding: 10px 14px; width: 85% !important; margin-left: auto; box-sizing: border-box;}
    [class*="st-key-msg-agent"] {background: rgba(16,185,129,0.12); border-left: 4px solid #10b981;
                                 border-radius: 10px; padding: 10px 14px; width: 85% !important; box-sizing: border-box;}
    </style>""", unsafe_allow_html=True)

    for i, (role, text) in enumerate(st.session_state.history):   # без аватарок: подпись «Вы» / «Агент»
        with st.container(key=f"msg-{'user' if role == 'user' else 'agent'}-{i}"):
            st.markdown(f"**Вы:** {text}" if role == "user" else f"**Агент:**\n\n{text}")

    def ui_event(text):
        st.session_state.trace.steps.append({"kind": "ui", "text": text})

    def handle(fn):
        try:
            ans = fn()
            st.session_state.pending = None
            st.session_state.history.append(("assistant", ans))
        except PendingConfirmation as p:
            st.session_state.pending = p.card
            ui_event(f"карточка подтверждения: {p.card['country']}, вылет {ru_date(p.card['trip_start'])} — "
                     "действие ждёт нажатия кнопки, модель его выполнить не может")
        st.rerun()

    if st.session_state.pending:
        card = st.session_state.pending
        with st.container(border=True):
            st.warning(f"**Подтвердите добавление в календарь** — {card['country']}, вылет {ru_date(card['trip_start'])} "
                       f"({card['basis']}: {card['processing_median_days']} дн.). {card.get('note', '')}")
            st.table(pd.DataFrame([{"Дата": ru_date(e["date"], weekday=True), "Событие": e["title"]}
                                   for e in card["events"]]).set_index("Дата"))
            b1, b2 = st.columns(2)
            if b1.button("✅ Добавить", width="stretch"):
                ui_event("пользователь нажал «Добавить»")
                handle(lambda: agent.resume(True))
            if b2.button("✖ Отмена", width="stretch"):
                ui_event("пользователь нажал «Отмена»")
                handle(lambda: agent.resume(False))

    if q := st.chat_input("Например: лечу в Испанию 2027-03-20, когда подавать?", disabled=bool(st.session_state.pending)):
        tools.FAULTS.clear()
        if fault != "нет":
            tools.FAULTS["get_country_metrics"] = ["timeout"] * (1 if "×1" in fault else 2)
            ui_event(f"подменён сбой: {fault}")
            st.session_state.reset_fault = True
        st.session_state.history.append(("user", q))
        handle(lambda: agent.ask(q))

    with st.expander("Трасса агента (шаги, вызовы, результаты, токены, стоимость)"):
        tot = st.session_state.trace.totals()
        cost = f", ≈ {tot['cost_rub']:.4f} ₽" if tot["cost_rub"] is not None else ""
        st.caption(f"За сессию: вызовов модели {tot['steps']}, инструментов {tot['tool_calls']}, "
                   f"токенов {tot['total_tokens']}{cost}")
        st.code("\n".join(format_steps(st.session_state.trace.steps)[-60:]) or "пока пусто", language=None)
