import hashlib
from io import BytesIO
from datetime import date
from pathlib import Path
from fpdf import FPDF
import matplotlib.pyplot as plt
import pandas as pd
import streamlit as st
from supabase import create_client, Client

st.set_page_config(
    page_title="Control de Consumo de Agua",
    page_icon="💧",
    layout="wide",
)

TOPE_CONTADOR = 100000.0  # Medidores de 5 dígitos enteros (máx. 99,999.99)
UMBRAL_VUELTA = 90000.0   # Si la lectura anterior es >= 90,000 y la nueva es menor, asume vuelta


def calcular_consumo(lectura_anterior: float, lectura_actual: float) -> tuple[float, bool, bool]:
    """
    Devuelve (consumo, hubo_vuelta, es_invalido).
    Si el medidor da la vuelta tras 99,999.99, suma lo restante hasta 100,000.00 + lectura_actual.
    """
    ant = float(lectura_anterior)
    act = float(lectura_actual)
    if act < ant:
        if ant >= UMBRAL_VUELTA:
            consumo = round((TOPE_CONTADOR - ant) + act, 2)
            return consumo, True, False
        return 0.0, False, True
    return round(act - ant, 2), False, False


# -------------------- AUTENTICACIÓN --------------------
def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def obtener_credenciales():
    try:
        usuario = st.secrets["auth"]["usuario"]
        pwd_hash = st.secrets["auth"]["password_hash"]
        return usuario, pwd_hash
    except Exception:
        return "admin", hash_password("admin")


def pantalla_login():
    usuario_valido, hash_valido = obtener_credenciales()

    st.title("💧 Control de Consumo de Agua")
    st.subheader("Iniciar sesión")

    with st.form("form_login"):
        usuario_ingresado = st.text_input("Usuario")
        password_ingresada = st.text_input("Contraseña", type="password")
        ingresar = st.form_submit_button("Entrar", type="primary")

    if ingresar:
        if (
            usuario_ingresado.strip() == usuario_valido
            and hash_password(password_ingresada) == hash_valido
        ):
            st.session_state["autenticado"] = True
            st.session_state["usuario_actual"] = usuario_ingresado.strip()
            st.rerun()
        else:
            st.error("Usuario o contraseña incorrectos.")


if not st.session_state.get("autenticado", False):
    pantalla_login()
    st.stop()


# -------------------- CONEXIÓN SUPABASE --------------------
@st.cache_resource
def get_supabase() -> Client:
    try:
        url = st.secrets["supabase"]["url"]
        key = st.secrets["supabase"]["key"]
        return create_client(url, key)
    except Exception:
        st.error(
            "No se encontraron las credenciales `[supabase]` en Secrets (`url` y `key`)."
        )
        st.stop()


supabase: Client = get_supabase()


# -------------------- OPERACIONES DE BASE DE DATOS --------------------
def obtener_medidores_orden_creacion(solo_activos=True) -> pd.DataFrame:
    query = (
        supabase.table("medidores")
        .select("id, codigo, ubicacion, empresa, lectura_inicial, activo")
        .order("id", desc=False)
    )
    if solo_activos:
        query = query.eq("activo", 1)
    res = query.execute()
    if not res.data:
        return pd.DataFrame(
            columns=["id", "codigo", "ubicacion", "empresa", "lectura_inicial", "activo"]
        )
    return pd.DataFrame(res.data)


def lectura_referencia_para_periodo(
    medidor_id: int, lectura_inicial: float, anio: int, mes: int
) -> float:
    res = (
        supabase.table("lecturas")
        .select("anio, mes, lectura_actual")
        .eq("medidor_id", medidor_id)
        .lte("anio", anio)
        .order("anio", desc=True)
        .order("mes", desc=True)
        .execute()
    )
    for row in res.data or []:
        r_anio = int(row["anio"])
        r_mes = int(row["mes"])
        if r_anio < anio or (r_anio == anio and r_mes < mes):
            return float(row["lectura_actual"])
    return float(lectura_inicial)


def ya_existe_lectura(medidor_id: int, anio: int, mes: int) -> bool:
    res = (
        supabase.table("lecturas")
        .select("id")
        .eq("medidor_id", medidor_id)
        .eq("anio", anio)
        .eq("mes", mes)
        .limit(1)
        .execute()
    )
    return bool(res.data)


def contar_registrados_periodo(anio: int, mes: int) -> int:
    med_activos = obtener_medidores_orden_creacion(solo_activos=True)
    if med_activos.empty:
        return 0
    ids_activos = set(med_activos["id"].tolist())
    res = (
        supabase.table("lecturas")
        .select("medidor_id")
        .eq("anio", anio)
        .eq("mes", mes)
        .execute()
    )
    registrados = {
        int(r["medidor_id"])
        for r in (res.data or [])
        if int(r["medidor_id"]) in ids_activos
    }
    return len(registrados)


def obtener_lecturas_anio(anio: int) -> pd.DataFrame:
    med_df = obtener_medidores_orden_creacion(solo_activos=False)
    if med_df.empty:
        return pd.DataFrame()

    res = (
        supabase.table("lecturas")
        .select(
            "id, medidor_id, anio, mes, lectura_anterior, lectura_actual, consumo, fecha_registro"
        )
        .eq("anio", anio)
        .execute()
    )
    if not res.data:
        return pd.DataFrame()

    lec_df = pd.DataFrame(res.data)
    med_info = med_df[["id", "codigo", "ubicacion", "empresa"]].rename(
        columns={"id": "medidor_id", "codigo": "medidor"}
    )
    df = lec_df.merge(med_info, on="medidor_id", how="inner")
    df = df.sort_values(by=["mes", "medidor_id"], ascending=[True, True])
    columnas = [
        "id",
        "medidor_id",
        "medidor",
        "ubicacion",
        "empresa",
        "anio",
        "mes",
        "lectura_anterior",
        "lectura_actual",
        "consumo",
        "fecha_registro",
    ]
    return df[columnas]


def actualizar_lectura(lectura_id: int, lectura_anterior: float, lectura_actual: float):
    consumo, _, _ = calcular_consumo(lectura_anterior, lectura_actual)
    (
        supabase.table("lecturas")
        .update(
            {
                "lectura_anterior": float(lectura_anterior),
                "lectura_actual": float(lectura_actual),
                "consumo": consumo,
                "fecha_registro": date.today().isoformat(),
            }
        )
        .eq("id", int(lectura_id))
        .execute()
    )


def eliminar_lectura(lectura_id: int):
    supabase.table("lecturas").delete().eq("id", int(lectura_id)).execute()


# -------------------- GRÁFICOS Y REPORTES A4 --------------------
def texto_pdf_seguro(texto: str) -> str:
    limpio = str(texto).replace("m³", "m3")
    return limpio.encode("latin-1", "replace").decode("latin-1")


def crear_grafico_consumo(
    df_filtrado: pd.DataFrame, anio: int, medidores_sel: list[str]
) -> BytesIO:
    meses_base = pd.DataFrame({"mes": range(1, 13)})
    meses_base["etiqueta_mes"] = meses_base["mes"].apply(lambda m: f"{m:02d}")
    etiquetas_mes = meses_base["etiqueta_mes"].tolist()
    x_base = list(range(len(etiquetas_mes)))

    fig, ax = plt.subplots(figsize=(10.5, 4.6), dpi=150)

    max_val = 0.0
    if len(medidores_sel) == 1:
        cod = medidores_sel[0]
        serie = df_filtrado.groupby("mes", as_index=False)["consumo"].sum()
        datos = meses_base.merge(serie, on="mes", how="left").fillna({"consumo": 0.0})
        datos["consumo"] = datos["consumo"].clip(lower=0.0)
        vals = datos["consumo"].tolist()
        max_val = max(vals) if vals else 0.0

        bars = ax.bar(x_base, vals, color="#38bdf8", width=0.52)
        for bar, h in zip(bars, vals):
            if h > 0:
                dentro = h >= max(max_val, 1.0) * 0.14
                ax.text(
                    bar.get_x() + bar.get_width() / 2,
                    h / 2 if dentro else h + (max(max_val, 1.0) * 0.02),
                    f"{cod}\n({h:g} m³)",
                    ha="center",
                    va="center" if dentro else "bottom",
                    fontsize=7.5,
                    fontweight="bold",
                    color="#0f172a",
                )
    else:
        pivote = (
            df_filtrado.pivot_table(
                index="mes",
                columns="medidor",
                values="consumo",
                aggfunc="sum",
                fill_value=0.0,
            )
            .reindex(range(1, 13), fill_value=0.0)
            .clip(lower=0.0)
        )
        n_med = len(medidores_sel)
        ancho = min(0.82 / max(n_med, 1), 0.36)
        paleta = [
            "#0284c7",
            "#16a34a",
            "#ea580c",
            "#9333ea",
            "#dc2626",
            "#0d9488",
            "#ca8a04",
            "#4f46e5",
        ]

        for idx, cod in enumerate(medidores_sel):
            vals = pivote[cod].tolist() if cod in pivote.columns else [0.0] * 12
            if vals:
                max_val = max(max_val, max(vals))
            desplazamiento = [x + (idx - (n_med - 1) / 2) * ancho for x in x_base]
            color_barra = paleta[idx % len(paleta)]
            bars = ax.bar(
                desplazamiento,
                vals,
                width=ancho,
                label=cod,
                color=color_barra,
            )

            for bar, h in zip(bars, vals):
                if h > 0:
                    ax.text(
                        bar.get_x() + bar.get_width() / 2,
                        h + (max(max_val, 1.0) * 0.02),
                        f"{cod}",
                        ha="center",
                        va="bottom",
                        fontsize=7,
                        fontweight="bold",
                        color=color_barra,
                        rotation=90 if n_med >= 4 else 0,
                    )

        ax.legend(title="Medidores", fontsize=8, title_fontsize=8, loc="upper left")

    margen_superior = 1.28 if len(medidores_sel) >= 4 else 1.18
    superior_y = max(max_val * margen_superior, 10.0)
    ax.set_ylim(0, superior_y)
    ax.set_xticks(x_base)
    ax.set_xticklabels(etiquetas_mes)
    ax.set_xlabel("Meses")
    ax.set_ylabel("Consumo en metros cúbicos (m³)")

    if len(medidores_sel) == 1:
        titulo_med = medidores_sel[0]
    elif len(medidores_sel) <= 5:
        titulo_med = ", ".join(medidores_sel)
    else:
        titulo_med = f"{len(medidores_sel)} medidores"

    ax.set_title(
        f"Consumo Mensual ({anio}) - Medidores: {titulo_med}",
        fontsize=11,
        fontweight="bold",
    )
    ax.grid(axis="y", linestyle="--", alpha=0.35)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)

    plt.tight_layout()
    buf = BytesIO()
    fig.savefig(buf, format="png", dpi=150)
    plt.close(fig)
    buf.seek(0)
    return buf


def generar_pdf_a4(
    df_filtrado: pd.DataFrame,
    por_medidor: pd.DataFrame,
    anio: int,
    medidores_sel: list[str],
    img_buffer: BytesIO,
    tarifa_m3: float = 0.0,
) -> bytes:
    """Genera un reporte en formato A4 (210x297 mm) optimizado para impresión."""
    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_margins(left=10, top=12, right=10)
    pdf.set_auto_page_break(auto=True, margin=12)
    pdf.add_page()

    ancho_util = pdf.w - pdf.l_margin - pdf.r_margin

    pdf.set_font("Helvetica", "B", 15)
    pdf.set_x(pdf.l_margin)
    pdf.cell(
        ancho_util,
        8,
        texto_pdf_seguro(f"Reporte Anual de Consumo de Agua (A4) - {anio}"),
        new_x="LMARGIN",
        new_y="NEXT",
    )

    pdf.set_font("Helvetica", "", 9.5)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(
        ancho_util,
        5,
        texto_pdf_seguro(f"Medidores: {', '.join(medidores_sel)}"),
    )

    pdf.set_x(pdf.l_margin)
    pdf.cell(
        ancho_util,
        5,
        texto_pdf_seguro(f"Fecha de emision: {date.today().isoformat()}"),
        new_x="LMARGIN",
        new_y="NEXT",
    )
    pdf.ln(2)

    total_anual = float(df_filtrado["consumo"].sum())
    meses_reg = int(df_filtrado["mes"].nunique())
    prom_mensual = total_anual / meses_reg if meses_reg else 0.0
    resumen_linea = (
        f"Total: {total_anual:,.2f} m3   |   Promedio mensual: {prom_mensual:,.2f} m3"
    )
    if tarifa_m3 > 0:
        monto_total = total_anual * tarifa_m3
        resumen_linea += f"   |   Estimado: {monto_total:,.2f} (tarifa {tarifa_m3:,.2f}/m3)"

    pdf.set_font("Helvetica", "B", 10)
    pdf.set_x(pdf.l_margin)
    pdf.cell(
        ancho_util,
        7,
        texto_pdf_seguro(resumen_linea),
        new_x="LMARGIN",
        new_y="NEXT",
    )
    pdf.ln(2)

    img_copia = BytesIO(img_buffer.getvalue())
    pdf.image(img_copia, x=pdf.l_margin, w=ancho_util)
    pdf.ln(4)

    pdf.set_font("Helvetica", "B", 11)
    pdf.set_x(pdf.l_margin)
    pdf.cell(ancho_util, 7, "Resumen por Medidor", new_x="LMARGIN", new_y="NEXT")

    pdf.set_font("Helvetica", "B", 8.5)
    pdf.set_fill_color(230, 240, 250)
    pdf.set_x(pdf.l_margin)
    pdf.cell(32, 6.5, "Medidor", border=1, fill=True)
    pdf.cell(56, 6.5, "Ubicacion", border=1, fill=True)
    pdf.cell(54, 6.5, "Empresa", border=1, fill=True)
    pdf.cell(
        48,
        6.5,
        "Consumo (m3)",
        border=1,
        align="R",
        fill=True,
        new_x="LMARGIN",
        new_y="NEXT",
    )

    pdf.set_font("Helvetica", "", 8.5)
    for _, row in por_medidor.iterrows():
        ubic_raw = (
            row["ubicacion"]
            if pd.notna(row["ubicacion"]) and str(row["ubicacion"]).strip()
            else "-"
        )
        emp_raw = (
            row["empresa"]
            if pd.notna(row["empresa"]) and str(row["empresa"]).strip()
            else "-"
        )
        ubic = texto_pdf_seguro(str(ubic_raw)[:26])
        emp = texto_pdf_seguro(str(emp_raw)[:25])

        pdf.set_x(pdf.l_margin)
        pdf.cell(32, 6, texto_pdf_seguro(row["medidor"]), border=1)
        pdf.cell(56, 6, ubic, border=1)
        pdf.cell(54, 6, emp, border=1)
        pdf.cell(
            48,
            6,
            f"{row['consumo']:,.2f}",
            border=1,
            align="R",
            new_x="LMARGIN",
            new_y="NEXT",
        )

    pdf.ln(5)

    pdf.set_font("Helvetica", "B", 11)
    pdf.set_x(pdf.l_margin)
    pdf.cell(ancho_util, 7, "Detalle Mensual de Lecturas", new_x="LMARGIN", new_y="NEXT")

    pdf.set_font("Helvetica", "B", 8)
    pdf.set_x(pdf.l_margin)
    pdf.cell(25, 6.5, "Medidor", border=1, fill=True)
    pdf.cell(42, 6.5, "Ubicacion", border=1, fill=True)
    pdf.cell(41, 6.5, "Empresa", border=1, fill=True)
    pdf.cell(18, 6.5, "Periodo", border=1, align="C", fill=True)
    pdf.cell(22, 6.5, "Lect. Ant.", border=1, align="R", fill=True)
    pdf.cell(22, 6.5, "Lect. Act.", border=1, align="R", fill=True)
    pdf.cell(
        20,
        6.5,
        "Cons. m3",
        border=1,
        align="R",
        fill=True,
        new_x="LMARGIN",
        new_y="NEXT",
    )

    pdf.set_font("Helvetica", "", 8)
    for _, row in df_filtrado.iterrows():
        ubic_raw = (
            row["ubicacion"]
            if pd.notna(row["ubicacion"]) and str(row["ubicacion"]).strip()
            else "-"
        )
        emp_raw = (
            row["empresa"]
            if pd.notna(row["empresa"]) and str(row["empresa"]).strip()
            else "-"
        )
        ubic = texto_pdf_seguro(str(ubic_raw)[:20])
        emp = texto_pdf_seguro(str(emp_raw)[:19])

        pdf.set_x(pdf.l_margin)
        pdf.cell(25, 5.8, texto_pdf_seguro(row["medidor"]), border=1)
        pdf.cell(42, 5.8, ubic, border=1)
        pdf.cell(41, 5.8, emp, border=1)
        pdf.cell(
            18, 5.8, f"{int(row['mes']):02d}/{int(row['anio'])}", border=1, align="C"
        )
        pdf.cell(22, 5.8, f"{row['lectura_anterior']:,.2f}", border=1, align="R")
        pdf.cell(22, 5.8, f"{row['lectura_actual']:,.2f}", border=1, align="R")
        pdf.cell(
            20,
            5.8,
            f"{row['consumo']:,.2f}",
            border=1,
            align="R",
            new_x="LMARGIN",
            new_y="NEXT",
        )

    return bytes(pdf.output())


# -------------------- FORMULARIO EN LOTE --------------------
def render_formulario_lote(anio: int, mes: int, clave_prefijo: str, titulo: str):
    st.subheader(titulo)
    medidores_df = obtener_medidores_orden_creacion(solo_activos=True)

    if medidores_df.empty:
        st.info("Primero registra al menos un medidor en la pestaña **⚙️ Medidores**.")
        return

    total_activos = len(medidores_df)
    registrados_mes = contar_registrados_periodo(anio, mes)
    st.caption(
        f"Periodo: **{mes:02d}/{anio}** | Registrados en el periodo: **{registrados_mes}/{total_activos}** | Orden: creación (más antiguo primero)."
    )

    filtro_txt = (
        st.text_input(
            "Buscar por código, ubicación o empresa (opcional)",
            placeholder="Ej. 1901, Azotea o nombre de empresa...",
            key=f"buscar_{clave_prefijo}_{anio}_{mes}",
        )
        .strip()
        .lower()
    )

    if filtro_txt:
        mask = (
            medidores_df["codigo"].fillna("").str.lower().str.contains(filtro_txt)
            | medidores_df["ubicacion"].fillna("").str.lower().str.contains(filtro_txt)
            | medidores_df["empresa"].fillna("").str.lower().str.contains(filtro_txt)
        )
        medidores_mostrados = medidores_df[mask]
    else:
        medidores_mostrados = medidores_df

    if medidores_mostrados.empty:
        st.info("No hay medidores que coincidan con el filtro.")
        return

    with st.form(f"form_lote_{clave_prefijo}"):
        h1, h2, h3, h4, h5, h6 = st.columns([1.2, 2.0, 2.0, 1.6, 1.8, 1.4])
        h1.markdown("**Medidor**")
        h2.markdown("**Ubicación**")
        h3.markdown("**Empresa**")
        h4.markdown("**Lect. anterior**")
        h5.markdown("**Lectura actual**")
        h6.markdown("**Consumo (m³)**")

        entradas = []
        for _, row in medidores_mostrados.iterrows():
            medidor_id = int(row["id"])
            codigo = row["codigo"]
            ubicacion = row["ubicacion"] or "-"
            empresa = row["empresa"] or "-"
            lectura_ant = lectura_referencia_para_periodo(
                medidor_id, float(row["lectura_inicial"]), anio, mes
            )
            existe = ya_existe_lectura(medidor_id, anio, mes)

            c1, c2, c3, c4, c5, c6 = st.columns([1.2, 2.0, 2.0, 1.6, 1.8, 1.4])
            with c1:
                st.write(f"**{codigo}**")
            with c2:
                st.write(ubicacion)
            with c3:
                st.write(empresa)
            with c4:
                st.write(f"{lectura_ant:,.2f}")
            with c5:
                valor_actual = st.number_input(
                    f"Lectura {codigo}",
                    min_value=0.0,
                    value=float(lectura_ant),
                    step=0.1,
                    format="%.2f",
                    key=f"num_{clave_prefijo}_{anio}_{mes}_{medidor_id}",
                    label_visibility="collapsed",
                )
            with c6:
                consumo_est, hubo_vuelta, _ = calcular_consumo(lectura_ant, float(valor_actual))
                etiqueta_cons = f"{consumo_est:,.2f} 🔄" if hubo_vuelta else f"{consumo_est:,.2f}"
                st.write(etiqueta_cons)

            entradas.append(
                {
                    "medidor_id": medidor_id,
                    "codigo": codigo,
                    "lectura_ant": lectura_ant,
                    "lectura_act": float(valor_actual),
                    "existe": existe,
                }
            )

        st.write("")
        registrar = st.form_submit_button("Registrar", type="primary")

    if registrar:
        alertas = []
        a_guardar = []

        for item in entradas:
            if item["existe"]:
                alertas.append(
                    f"**{item['codigo']}**: ya tiene un registro guardado para {mes:02d}/{anio}."
                )
                continue

            consumo, _, es_invalido = calcular_consumo(
                item["lectura_ant"], item["lectura_act"]
            )
            if es_invalido:
                alertas.append(
                    f"**{item['codigo']}**: la lectura actual ({item['lectura_act']:,.2f}) es menor que la anterior ({item['lectura_ant']:,.2f})."
                )
                continue

            a_guardar.append(
                {
                    "medidor_id": item["medidor_id"],
                    "anio": anio,
                    "mes": mes,
                    "lectura_anterior": item["lectura_ant"],
                    "lectura_actual": item["lectura_act"],
                    "consumo": consumo,
                    "fecha_registro": date.today().isoformat(),
                }
            )

        for msg in alertas:
            st.warning(msg)

        if a_guardar:
            supabase.table("lecturas").insert(a_guardar).execute()
            st.success(
                f"Se registraron {len(a_guardar)} lectura(s) para {mes:02d}/{anio}."
            )
            st.rerun()
        elif not alertas:
            st.info("No había lecturas nuevas para registrar.")


# -------------------- ENCABEZADO Y NAVEGACIÓN --------------------
col_titulo, col_sesion = st.columns([4, 1])
with col_titulo:
    st.title("💧 Control de Consumo de Agua")
with col_sesion:
    st.write("")
    st.caption(f"Sesión: **{st.session_state.get('usuario_actual', 'admin')}**")
    if st.button("Cerrar sesión"):
        st.session_state["autenticado"] = False
        st.rerun()

seccion = st.radio(
    "Sección",
    [
        "📝 Cargar Lectura",
        "🕒 Consumos anteriores",
        "📊 Dashboard Anual",
        "⚙️ Medidores",
    ],
    horizontal=True,
    label_visibility="collapsed",
)

st.divider()

# -------------------- 1. CARGAR LECTURA (MES ACTUAL) --------------------
if seccion == "📝 Cargar Lectura":
    hoy = date.today()
    render_formulario_lote(
        anio=hoy.year,
        mes=hoy.month,
        clave_prefijo="actual",
        titulo="Cargar Lectura del Mes",
    )

# -------------------- 2. CONSUMOS ANTERIORES + CORRECCIÓN --------------------
elif seccion == "🕒 Consumos anteriores":
    st.subheader("Registro de Consumos Anteriores")
    col1, col2 = st.columns(2)
    hoy = date.today()
    with col1:
        anio_ant = st.number_input(
            "Año",
            min_value=2020,
            max_value=2100,
            value=hoy.year,
            step=1,
            key="anio_hist",
        )
    with col2:
        mes_default = hoy.month - 1 if hoy.month > 1 else 12
        mes_ant = st.selectbox(
            "Mes",
            options=list(range(1, 13)),
            index=mes_default - 1,
            format_func=lambda m: f"{m:02d}",
            key="mes_hist",
        )

    st.divider()
    render_formulario_lote(
        anio=int(anio_ant),
        mes=int(mes_ant),
        clave_prefijo="anterior",
        titulo=f"Lecturas para {int(mes_ant):02d}/{int(anio_ant)}",
    )

    st.divider()
    st.subheader(f"Editar o eliminar lecturas registradas en {int(anio_ant)}")
    df_hist_anio = obtener_lecturas_anio(int(anio_ant))
    if not df_hist_anio.empty:
        opciones_lec = {
            f"#{int(r['id'])} | {int(r['mes']):02d}/{int(r['anio'])} | {r['medidor']} ({r['empresa'] or 'Sin empresa'}) -> {r['consumo']:,.2f} m³": int(
                r["id"]
            )
            for _, r in df_hist_anio.iterrows()
        }
        etiqueta_sel = st.selectbox(
            "Selecciona una lectura para corregir o borrar",
            options=list(opciones_lec.keys()),
        )
        lec_id_sel = opciones_lec[etiqueta_sel]
        fila_lec = df_hist_anio[df_hist_anio["id"] == lec_id_sel].iloc[0]

        with st.form("form_editar_lectura"):
            e1, e2 = st.columns(2)
            with e1:
                nueva_ant = st.number_input(
                    "Lectura anterior",
                    min_value=0.0,
                    value=float(fila_lec["lectura_anterior"]),
                    step=0.1,
                    format="%.2f",
                )
            with e2:
                nueva_act = st.number_input(
                    "Lectura actual",
                    min_value=0.0,
                    value=float(fila_lec["lectura_actual"]),
                    step=0.1,
                    format="%.2f",
                )
            b_act, b_del = st.columns(2)
            guardar_ed = b_act.form_submit_button("Guardar corrección", type="primary")
            borrar_ed = b_del.form_submit_button("Eliminar lectura")

        if guardar_ed:
            _, _, es_invalido_ed = calcular_consumo(nueva_ant, nueva_act)
            if es_invalido_ed:
                st.error("La lectura actual no puede ser menor que la lectura anterior.")
            else:
                actualizar_lectura(lec_id_sel, nueva_ant, nueva_act)
                st.success("Lectura actualizada.")
                st.rerun()

        if borrar_ed:
            eliminar_lectura(lec_id_sel)
            st.success("Lectura eliminada.")
            st.rerun()

# -------------------- 3. DASHBOARD ANUAL --------------------
elif seccion == "📊 Dashboard Anual":
    st.subheader("Dashboard Anual de Consumo")

    df_todos_med = obtener_medidores_orden_creacion(solo_activos=False)
    lista_codigos = df_todos_med["codigo"].tolist() if not df_todos_med.empty else []
    empresas_unicas = (
        sorted(
            [
                e.strip()
                for e in df_todos_med["empresa"].dropna().tolist()
                if e.strip()
            ]
        )
        if not df_todos_med.empty
        else []
    )

    f1, f2, f3 = st.columns([1, 1.5, 2.5])
    with f1:
        anio_dash = st.number_input(
            "Año",
            min_value=2020,
            max_value=2100,
            value=date.today().year,
            step=1,
            key="anio_dash",
        )
    with f2:
        empresas_sel = st.multiselect(
            "Filtrar por empresa(s)",
            options=empresas_unicas,
            default=[],
        )
    with f3:
        if empresas_sel and not df_todos_med.empty:
            sugeridos = df_todos_med[df_todos_med["empresa"].isin(empresas_sel)][
                "codigo"
            ].tolist()
        else:
            sugeridos = lista_codigos

        medidores_sel = st.multiselect(
            "Medidor(es) a incluir en reporte y gráfico",
            options=lista_codigos,
            default=sugeridos,
        )

    tarifa_m3 = st.number_input(
        "Tarifa referencia por m³ (opcional, 0 si solo deseas m³)",
        min_value=0.0,
        value=0.0,
        step=0.1,
        format="%.2f",
    )

    df_anio = obtener_lecturas_anio(int(anio_dash))

    if df_anio.empty:
        st.info(f"No hay lecturas registradas para el año {int(anio_dash)}.")
    elif not medidores_sel:
        st.warning("Selecciona al menos un medidor para mostrar el gráfico y la tabla.")
    else:
        df_filtrado = df_anio[df_anio["medidor"].isin(medidores_sel)].copy()

        if df_filtrado.empty:
            st.info(
                "No hay lecturas registradas para los medidores seleccionados en este año."
            )
        else:
            total_anual = float(df_filtrado["consumo"].sum())
            meses_con_datos = int(df_filtrado["mes"].nunique())
            promedio_mensual = total_anual / meses_con_datos if meses_con_datos else 0.0
            top_medidor = df_filtrado.groupby("medidor")["consumo"].sum().idxmax()

            k1, k2, k3 = st.columns(3)
            k1.metric("Consumo total (selección)", f"{total_anual:,.2f} m³")
            k2.metric("Promedio por mes registrado", f"{promedio_mensual:,.2f} m³")
            k3.metric("Mayor consumo en selección", top_medidor)

            if tarifa_m3 > 0:
                st.info(
                    f"Monto estimado según tarifa ({tarifa_m3:,.2f} / m³): **{total_anual * tarifa_m3:,.2f}**"
                )

            st.markdown("### Consumo mensual (Enero – Diciembre)")
            img_buffer = crear_grafico_consumo(
                df_filtrado=df_filtrado,
                anio=int(anio_dash),
                medidores_sel=medidores_sel,
            )
            st.image(img_buffer, use_container_width=True)

            st.markdown("### Resumen por medidor y empresa")
            por_medidor = (
                df_filtrado.groupby(
                    ["medidor", "ubicacion", "empresa"], dropna=False, as_index=False
                )["consumo"]
                .sum()
                .sort_values("consumo", ascending=False)
            )
            if tarifa_m3 > 0:
                por_medidor["monto_estimado"] = (por_medidor["consumo"] * tarifa_m3).round(
                    2
                )
            st.dataframe(por_medidor, use_container_width=True, hide_index=True)

            st.markdown("### Detalle de lecturas")
            st.dataframe(df_filtrado, use_container_width=True, hide_index=True)

            sufijo_med = (
                medidores_sel[0]
                if len(medidores_sel) == 1
                else f"{len(medidores_sel)}_medidores"
            )
            pdf_bytes = generar_pdf_a4(
                df_filtrado=df_filtrado,
                por_medidor=por_medidor,
                anio=int(anio_dash),
                medidores_sel=medidores_sel,
                img_buffer=img_buffer,
                tarifa_m3=float(tarifa_m3),
            )

            d1, d2, d3 = st.columns(3)
            with d1:
                st.download_button(
                    label="📄 Descargar reporte A4 (PDF)",
                    data=pdf_bytes,
                    file_name=f"reporte_A4_agua_{int(anio_dash)}_{sufijo_med}.pdf",
                    mime="application/pdf",
                    type="primary",
                )
            with d2:
                csv = df_filtrado.to_csv(index=False).encode("utf-8")
                st.download_button(
                    label="⬇️ Descargar tabla (CSV)",
                    data=csv,
                    file_name=f"consumo_{int(anio_dash)}_{sufijo_med}.csv",
                    mime="text/csv",
                )
            with d3:
                st.download_button(
                    label="🖼️ Descargar gráfica (PNG)",
                    data=img_buffer.getvalue(),
                    file_name=f"grafico_{int(anio_dash)}_{sufijo_med}.png",
                    mime="image/png",
                )


# -------------------- 4. MEDIDORES --------------------
elif seccion == "⚙️ Medidores":
    st.subheader("Registrar y Administrar Medidores")

    with st.form("form_medidor", clear_on_submit=True):
        c1, c2, c3, c4 = st.columns(4)
        with c1:
            codigo = st.text_input("Código o número*", placeholder="Ej. 1901 o MED-01")
        with c2:
            ubicacion = st.text_input("Ubicación", placeholder="Ej. Azotea / Piso 2")
        with c3:
            empresa = st.text_input(
                "Nombre de empresa", placeholder="Ej. Inversiones del Sur SAC"
            )
        with c4:
            lectura_ini = st.number_input(
                "Lectura inicial (m³)",
                min_value=0.0,
                value=0.0,
                step=0.1,
                format="%.2f",
            )
        guardar_med = st.form_submit_button("Registrar medidor", type="primary")

    if guardar_med:
        if not codigo.strip():
            st.error("El código del medidor es obligatorio.")
        else:
            try:
                supabase.table("medidores").insert(
                    {
                        "codigo": codigo.strip().upper(),
                        "ubicacion": ubicacion.strip(),
                        "empresa": empresa.strip(),
                        "lectura_inicial": float(lectura_ini),
                        "activo": 1,
                    }
                ).execute()
                st.success(f"Medidor **{codigo.strip().upper()}** registrado.")
                st.rerun()
            except Exception as e:
                if "duplicate" in str(e).lower() or "unique" in str(e).lower():
                    st.error("Ya existe un medidor con ese código.")
                else:
                    st.error(f"Error al registrar: {e}")

    st.markdown("### Medidores registrados")
    todos_med = obtener_medidores_orden_creacion(solo_activos=False)
    if todos_med.empty:
        st.info("Aún no has registrado medidores.")
    else:
        st.dataframe(todos_med, use_container_width=True, hide_index=True)

        st.markdown("### Editar medidor existente")
        mapa_med = {
            f"{r['codigo']} — {r['ubicacion'] or 'Sin ubicación'} ({r['empresa'] or 'Sin empresa'})": int(
                r["id"]
            )
            for _, r in todos_med.iterrows()
        }
        med_sel_txt = st.selectbox(
            "Selecciona el medidor a modificar", options=list(mapa_med.keys())
        )
        med_id_edit = mapa_med[med_sel_txt]
        fila_m = todos_med[todos_med["id"] == med_id_edit].iloc[0]

        with st.form("form_editar_medidor"):
            m1, m2, m3, m4 = st.columns([2.2, 2.2, 1.6, 1.4])
            with m1:
                edit_ubic = st.text_input(
                    "Ubicación", value=str(fila_m["ubicacion"] or "")
                )
            with m2:
                edit_emp = st.text_input(
                    "Nombre de empresa", value=str(fila_m["empresa"] or "")
                )
            with m3:
                edit_ini = st.number_input(
                    "Lectura inicial (m³)",
                    min_value=0.0,
                    value=float(fila_m["lectura_inicial"]),
                    step=0.1,
                    format="%.2f",
                )
            with m4:
                edit_activo = st.selectbox(
                    "Estado",
                    options=[1, 0],
                    index=0 if int(fila_m["activo"]) == 1 else 1,
                    format_func=lambda x: "Activo" if x == 1 else "Inactivo",
                )
            guardar_cambios_med = st.form_submit_button(
                "Guardar cambios del medidor", type="primary"
            )

        if guardar_cambios_med:
            (
                supabase.table("medidores")
                .update(
                    {
                        "ubicacion": edit_ubic.strip(),
                        "empresa": edit_emp.strip(),
                        "lectura_inicial": float(edit_ini),
                        "activo": int(edit_activo),
                    }
                )
                .eq("id", med_id_edit)
                .execute()
            )
            st.success(f"Medidor **{fila_m['codigo']}** actualizado.")
            st.rerun()
