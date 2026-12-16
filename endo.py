import json
import os
import re
import sqlite3
from datetime import datetime
import pandas as pd
import streamlit as st
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

# ==========================================
# CONFIGURACIÓN GENERAL Y BASE DE DATOS
# ==========================================
st.set_page_config(
    page_title="EndoAssistant - Sistema de Gestión Endocrinológica",
    page_icon="🩺",
    layout="wide",
)

DB_PATH = "endo_assistant.db"


def get_conn():
    return sqlite3.connect(DB_PATH, check_same_thread=False)


def init_db():
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS pacientes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo TEXT UNIQUE NOT NULL,
            edad INTEGER,
            sexo TEXT,
            diagnostico_principal TEXT,
            medicacion_actual TEXT,
            notas_base TEXT,
            creado_en TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS consultas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo_paciente TEXT NOT NULL,
            fecha TEXT NOT NULL,
            motivo TEXT,
            peso_kg REAL,
            talla_cm REAL,
            glucemia_mg_dl REAL,
            insulina_uui_ml REAL,
            resumen_clinico TEXT,
            soap_ia TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS evaluaciones_tirads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            codigo_paciente TEXT,
            fecha TEXT NOT NULL,
            tamano_mm REAL,
            puntos_total INTEGER,
            categoria_tirads TEXT,
            conducta_sugerida TEXT,
            detalle_json TEXT
        )
        """
    )
    conn.commit()
    conn.close()


init_db()


# ==========================================
# ESQUEMAS ESTRUCTURADOS PARA GEMINI
# ==========================================
class ParametroLab(BaseModel):
    analito: str = Field(description="Nombre del estudio (ej. TSH, T4 Libre, HbA1c, Glucemia, Vitamina D)")
    valor: str = Field(description="Valor numérico obtenido")
    unidad: str = Field(description="Unidad de medida")
    rango_referencia: str = Field(description="Rango de referencia del laboratorio si figura")
    estado: str = Field(description="Normal, Alto, Bajo o No determinable")


class ResumenLaboratorio(BaseModel):
    fecha_estudio: str = Field(description="Fecha del análisis o 'No especificada'")
    parametros: list[ParametroLab]
    alertas_ejes: list[str] = Field(description="Observaciones sobre relación entre ejes hormonales")


class SugerenciaTirads(BaseModel):
    ecogenicidad_idx: int = Field(description="0=Anecogénico, 1=Hiperecogénico/Isoecogénico, 2=Hipoecogénico, 3=Muy hipoecogénico")
    forma_idx: int = Field(description="0=Más ancho que alto, 1=Más alto que ancho")
    margenes_idx: int = Field(description="0=Liso, 1=Indefinido, 2=Lobulado e irregular, 3=Extensión extratiroidea")
    focos_idx: int = Field(description="0=Ninguno/Cola de cometa, 1=Macrocalcificaciones, 2=Calcificaciones periféricas, 3=Focos puntiformes ecogénicos")
    tamano_mm_detectado: float | None = Field(default=None, description="Tamaño mayor en mm si figura en el informe")
    justificacion: str = Field(description="Breve justificación basada estrictamente en el informe")


# ==========================================
# FUNCIONES DE PRIVACIDAD Y CÁLCULO CLÍNICO
# ==========================================
def anonimizar_texto(texto: str) -> str:
    texto = re.sub(r"\b\d{7,8}\b", "[DNI_OCULTO]", texto)
    texto = re.sub(r"\b[\w\.-]+@[\w\.-]+\.\w{2,4}\b", "[EMAIL_OCULTO]", texto)
    texto = re.sub(r"\b(?:\+?54)?\s?(?:9)?\s?\d{2,4}[\s-]?\d{6,8}\b", "[TEL_OCULTO]", texto)
    return texto


def obtener_cliente(api_key: str) -> genai.Client:
    clave = (api_key or "").strip()
    if not clave:
        raise ValueError("Ingresá una GEMINI_API_KEY válida en la barra lateral.")
    return genai.Client(api_key=clave)


def calcular_tirads_acr(ecogenicidad_pts: int, forma_pts: int, margenes_pts: int, focos_pts: int, tamano_mm: float | None):
    total = ecogenicidad_pts + forma_pts + margenes_pts + focos_pts
    if total == 0:
        categoria = "TR1 - Benigno"
        umbral_paaf = None
        conducta = "No requiere PAAF ni seguimiento ecográfico rutinario por nódulo TR1."
    elif total <= 2:
        categoria = "TR2 - No sospechoso"
        umbral_paaf = None
        conducta = "No requiere PAAF por criterio ACR TI-RADS."
    elif total == 3:
        categoria = "TR3 - Levemente sospechoso"
        umbral_paaf = 25.0
        conducta = "Considerar PAAF si el tamaño mayor es >= 25 mm. Seguimiento si >= 15 mm."
    elif 4 <= total <= 6:
        categoria = "TR4 - Moderadamente sospechoso"
        umbral_paaf = 15.0
        conducta = "Considerar PAAF si el tamaño mayor es >= 15 mm. Seguimiento si >= 10 mm."
    else:
        categoria = "TR5 - Altamente sospechoso"
        umbral_paaf = 10.0
        conducta = "Considerar PAAF si el tamaño mayor es >= 10 mm. Seguimiento anual si >= 5 mm."

    paaf_indicada = None
    if umbral_paaf is not None and tamano_mm is not None and tamano_mm > 0:
        paaf_indicada = tamano_mm >= umbral_paaf

    return total, categoria, umbral_paaf, paaf_indicada, conducta


# ==========================================
# FUNCIONES DE IA (GEMINI)
# ==========================================
def ia_sugerir_tirads(api_key: str, modelo: str, texto_eco: str, archivo_bytes=None, mime_type=None) -> SugerenciaTirads:
    client = obtener_cliente(api_key)
    contenidos = []
    if archivo_bytes and mime_type:
        contenidos.append(types.Part.from_bytes(data=archivo_bytes, mime_type=mime_type))

    prompt = (
        "Analizá este informe de ecografía tiroidea (ignorando datos filiatorios del paciente) "
        "y devolvé los índices correspondientes a ACR TI-RADS para el nódulo principal.\n"
        "- ecogenicidad_idx: 0=Anecogénico, 1=Hiperecogénico/Isoecogénico, 2=Hipoecogénico, 3=Muy hipoecogénico\n"
        "- forma_idx: 0=Más ancho que alto, 1=Más alto que ancho\n"
        "- margenes_idx: 0=Liso, 1=Indefinido, 2=Lobulado e irregular, 3=Extensión extratiroidea\n"
        "- focos_idx: 0=Ninguno/Cola de cometa, 1=Macrocalcificaciones, 2=Calcificaciones periféricas, 3=Focos puntiformes ecogénicos"
    )
    if texto_eco.strip():
        prompt += f"\n\nTexto del informe:\n{anonimizar_texto(texto_eco)}"

    contenidos.append(prompt)
    resp = client.models.generate_content(
        model=modelo,
        contents=contenidos,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=SugerenciaTirads,
            temperature=0.1,
        ),
    )
    return SugerenciaTirads.model_validate_json(resp.text)


def ia_generar_soap(api_key: str, modelo: str, contexto: str) -> str:
    client = obtener_cliente(api_key)
    prompt = (
        "Actuás como asistente clínico especializado en endocrinología para un médico especialista. "
        "Con estos datos anonimizados, redactá:\n"
        "1. **Evolución SOAP** (Subjetivo, Objetivo, Análisis, Plan).\n"
        "2. **Puntos a verificar** (adherencia, horarios, interacciones, estudios pendientes).\n"
        "3. **Indicaciones claras para el paciente**.\n\n"
        f"Datos clínicos:\n{anonimizar_texto(contexto)}"
    )
    resp = client.models.generate_content(
        model=modelo,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.2),
    )
    return resp.text


def ia_leer_laboratorio(api_key: str, modelo: str, archivo_bytes: bytes, mime_type: str) -> ResumenLaboratorio:
    client = obtener_cliente(api_key)
    resp = client.models.generate_content(
        model=modelo,
        contents=[
            types.Part.from_bytes(data=archivo_bytes, mime_type=mime_type),
            "Extraé los analitos, valores, unidades, rangos de referencia y estado de este estudio "
            "(omitiendo datos personales del paciente), y listá alertas de ejes hormonales.",
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ResumenLaboratorio,
            temperature=0.1,
        ),
    )
    return ResumenLaboratorio.model_validate_json(resp.text)


# ==========================================
# BARRA LATERAL Y NAVEGACIÓN PRINCIPAL
# ==========================================
with st.sidebar:
    st.markdown("## 🩺 EndoAssistant")
    st.caption("Sistema de Gestión Endocrinológica")
    st.divider()

    seccion = st.radio(
        "Navegación",
        [
            "🔍 Búsqueda y Ficha de Paciente",
            "📝 Nuevo Paciente / Nueva Consulta",
            "💊 Calculadora Endocrina",
            "🔬 Evaluación TI-RADS Tiroidea",
            "📁 Importar / Exportar Datos",
        ],
        label_visibility="visible",
    )

    st.divider()
    st.markdown("### 🤖 Configuración IA (Gemini)")
    api_key = st.text_input(
        "Gemini API Key",
        value=os.environ.get("GEMINI_API_KEY", ""),
        type="password",
        help="Obtenela gratis en Google AI Studio o configurá GEMINI_API_KEY en tu entorno",
    )
    modelo_ia = st.selectbox(
        "Modelo",
        ["gemini-2.5-flash", "gemini-2.5-flash-lite"],
        index=0,
    )
    st.caption("🔒 Recordá usar códigos internos y no subir datos filiatorios sensibles.")


# ==========================================
# 1. BÚSQUEDA Y FICHA DE PACIENTE
# ==========================================
if seccion == "🔍 Búsqueda y Ficha de Paciente":
    st.title("🔍 Búsqueda y Ficha de Paciente")

    conn = get_conn()
    df_pac = pd.read_sql_query("SELECT * FROM pacientes ORDER BY id DESC", conn)
    conn.close()

    if df_pac.empty:
        st.info("Todavía no hay pacientes cargados. Podés crear uno en **Nuevo Paciente / Nueva Consulta**.")
    else:
        filtro = st.text_input("Buscar por código o diagnóstico", placeholder="Ej: PAC-001 o Hipotiroidismo")
        if filtro.strip():
            mask = (
                df_pac["codigo"].astype(str).str.contains(filtro, case=False, na=False)
                | df_pac["diagnostico_principal"].astype(str).str.contains(filtro, case=False, na=False)
            )
            df_filtrado = df_pac[mask]
        else:
            df_filtrado = df_pac

        st.dataframe(df_filtrado[["codigo", "edad", "sexo", "diagnostico_principal", "medicacion_actual", "creado_en"]], use_container_width=True)

        codigos = df_filtrado["codigo"].tolist()
        if codigos:
            sel_codigo = st.selectbox("Seleccionar ficha de paciente", codigos)
            pac_row = df_pac[df_pac["codigo"] == sel_codigo].iloc[0]

            c1, c2, c3 = st.columns(3)
            c1.metric("Código", pac_row["codigo"])
            c2.metric("Edad / Sexo", f"{pac_row['edad']} años · {pac_row['sexo']}")
            c3.metric("Diagnóstico principal", pac_row["diagnostico_principal"] or "Sin registrar")

            st.markdown(f"**Medicación actual:** {pac_row['medicacion_actual'] or 'No especificada'}")
            st.markdown(f"**Notas base:** {pac_row['notas_base'] or 'Sin notas'}")

            conn = get_conn()
            df_cons = pd.read_sql_query(
                "SELECT * FROM consultas WHERE codigo_paciente = ? ORDER BY id DESC",
                conn,
                params=(sel_codigo,),
            )
            df_tir = pd.read_sql_query(
                "SELECT * FROM evaluaciones_tirads WHERE codigo_paciente = ? ORDER BY id DESC",
                conn,
                params=(sel_codigo,),
            )
            conn.close()

            st.subheader("Historial de Consultas")
            if df_cons.empty:
                st.caption("Sin consultas registradas para este código.")
            else:
                for _, r in df_cons.iterrows():
                    with st.expander(f"Consulta #{r['id']} — {r['fecha']} ({r['motivo']})"):
                        st.write(f"**IMC:** {round(r['peso_kg'] / ((r['talla_cm']/100)**2), 1) if r['talla_cm'] else 'N/A'} kg/m²")
                        st.write(r["resumen_clinico"])
                        if r["soap_ia"]:
                            st.divider()
                            st.markdown("**Borrador SOAP (IA):**")
                            st.markdown(r["soap_ia"])

            st.subheader("Evaluaciones TI-RADS Registradas")
            if df_tir.empty:
                st.caption("Sin evaluaciones TI-RADS registradas para este código.")
            else:
                st.dataframe(df_tir[["id", "fecha", "tamano_mm", "puntos_total", "categoria_tirads", "conducta_sugerida"]], use_container_width=True)


# ==========================================
# 2. NUEVO PACIENTE / NUEVA CONSULTA
# ==========================================
elif seccion == "📝 Nuevo Paciente / Nueva Consulta":
    st.title("📝 Nuevo Paciente / Nueva Consulta")

    tab_alta, tab_cons, tab_lab = st.tabs([
        "👤 Registrar / Actualizar Paciente",
        "🩺 Nueva Consulta + Asistente SOAP (IA)",
        "🧪 Lector de Laboratorios (IA)",
    ])

    with tab_alta:
        with st.form("form_paciente"):
            c1, c2, c3 = st.columns(3)
            codigo = c1.text_input("Código interno (anonimizado)", value="PAC-001")
            edad = c2.number_input("Edad", min_value=0, max_value=120, value=40)
            sexo = c3.selectbox("Sexo biológico", ["Femenino", "Masculino", "Otro"])

            diag = st.text_input("Diagnóstico principal", placeholder="Ej: Hipotiroidismo primario / DM2")
            meds = st.text_area("Medicación actual y dosis", height=80, placeholder="Ej: Levotiroxina 75 mcg/día en ayunas")
            notas = st.text_area("Antecedentes relevantes", height=80)

            if st.form_submit_button("Guardar Paciente", type="primary"):
                conn = get_conn()
                cur = conn.cursor()
                cur.execute(
                    """
                    INSERT INTO pacientes (codigo, edad, sexo, diagnostico_principal, medicacion_actual, notas_base, creado_en)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(codigo) DO UPDATE SET
                        edad=excluded.edad,
                        sexo=excluded.sexo,
                        diagnostico_principal=excluded.diagnostico_principal,
                        medicacion_actual=excluded.medicacion_actual,
                        notas_base=excluded.notas_base
                    """,
                    (codigo.strip(), edad, sexo, diag.strip(), meds.strip(), notas.strip(), datetime.now().strftime("%Y-%m-%d %H:%M")),
                )
                conn.commit()
                conn.close()
                st.success(f"Paciente `{codigo}` guardado correctamente.")

    with tab_cons:
        conn = get_conn()
        codigos_db = [r[0] for r in conn.execute("SELECT codigo FROM pacientes ORDER BY codigo").fetchall()]
        conn.close()

        col_izq, col_der = st.columns([1, 1])

        with col_izq:
            cod_cons = st.selectbox("Código de paciente", codigos_db if codigos_db else ["PAC-001"])
            motivo = st.selectbox(
                "Motivo de consulta",
                ["Control tiroideo", "Diabetes / Glucemia", "Obesidad / Síndrome metabólico", "Nódulo tiroideo", "Suprarrenal / Hipófisis", "Otro"],
            )
            a1, a2 = st.columns(2)
            peso = a1.number_input("Peso (kg)", min_value=1.0, max_value=300.0, value=70.0, step=0.5)
            talla = a2.number_input("Talla (cm)", min_value=50.0, max_value=230.0, value=165.0, step=1.0)

            b1, b2 = st.columns(2)
            gluc = b1.number_input("Glucemia ayunas (mg/dL)", min_value=0.0, max_value=600.0, value=0.0, step=1.0)
            ins = b2.number_input("Insulina basal (µUI/mL)", min_value=0.0, max_value=200.0, value=0.0, step=0.5)

            resumen = st.text_area("Evolución, síntomas, laboratorios recientes y plan", height=160)

            c_btn1, c_btn2 = st.columns(2)
            guardar_solo = c_btn1.button("Guardar Consulta", use_container_width=True)
            generar_soap = c_btn2.button("Generar SOAP con IA y Guardar", type="primary", use_container_width=True)

        with col_der:
            st.subheader("Salida del Asistente Clínico (IA)")
            soap_texto = ""
            if generar_soap:
                if not resumen.strip():
                    st.warning("Completá la evolución o datos clínicos antes de consultar a la IA.")
                else:
                    imc_val = peso / ((talla / 100) ** 2)
                    homa_val = (gluc * ins) / 405 if (gluc > 0 and ins > 0) else None
                    ctx = (
                        f"Paciente: {cod_cons} | Motivo: {motivo}\n"
                        f"Peso: {peso} kg | Talla: {talla} cm | IMC: {imc_val:.2f} kg/m²\n"
                        f"Glucemia: {gluc} mg/dL | Insulina: {ins} µUI/mL"
                        + (f" | HOMA-IR: {homa_val:.2f}" if homa_val else "")
                        + f"\nNotas: {resumen}"
                    )
                    with st.spinner("Generando evolución SOAP..."):
                        try:
                            soap_texto = ia_generar_soap(api_key, modelo_ia, ctx)
                            st.session_state["ultimo_soap"] = soap_texto
                            guardar_solo = True
                        except Exception as e:
                            st.error(f"Error en IA: {e}")

            if "ultimo_soap" in st.session_state and st.session_state["ultimo_soap"]:
                st.markdown(st.session_state["ultimo_soap"])

            if guardar_solo:
                conn = get_conn()
                cur = conn.cursor()
                cur.execute(
                    """
                    INSERT INTO consultas (codigo_paciente, fecha, motivo, peso_kg, talla_cm, glucemia_mg_dl, insulina_uui_ml, resumen_clinico, soap_ia)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cod_cons,
                        datetime.now().strftime("%Y-%m-%d %H:%M"),
                        motivo,
                        peso,
                        talla,
                        gluc,
                        ins,
                        anonimizar_texto(resumen),
                        st.session_state.get("ultimo_soap", ""),
                    ),
                )
                conn.commit()
                conn.close()
                st.success("Consulta guardada en la base de datos.")

    with tab_lab:
        st.subheader("Extracción Estructurada de Laboratorios (PDF o Imagen)")
        archivo_lab = st.file_uploader("Subí el estudio bioquímico/hormonal (sin datos personales)", type=["pdf", "png", "jpg", "jpeg"])
        if archivo_lab and st.button("Analizar Laboratorio con IA", type="primary"):
            with st.spinner("Extrayendo analitos..."):
                try:
                    res_lab = ia_leer_laboratorio(api_key, modelo_ia, archivo_lab.read(), archivo_lab.type)
                    st.write(f"**Fecha detectada:** {res_lab.fecha_estudio}")
                    if res_lab.parametros:
                        st.dataframe([p.model_dump() for p in res_lab.parametros], use_container_width=True)
                    if res_lab.alertas_ejes:
                        st.markdown("**Alertas / Observaciones de ejes:**")
                        for a in res_lab.alertas_ejes:
                            st.warning(a)
                except Exception as e:
                    st.error(f"Error al procesar laboratorio: {e}")


# ==========================================
# 3. CALCULADORA ENDOCRINA
# ==========================================
elif seccion == "💊 Calculadora Endocrina":
    st.title("💊 Calculadora Endocrina")

    calc_tipo = st.selectbox(
        "Seleccionar cálculo",
        [
            "IMC y HOMA-IR",
            "Corrección de Calcio Sérico por Albúmina",
            "Requerimiento Estimado de Levotiroxina (1.6 mcg/kg)",
        ],
    )

    if calc_tipo == "IMC y HOMA-IR":
        c1, c2 = st.columns(2)
        peso = c1.number_input("Peso (kg)", min_value=1.0, max_value=300.0, value=75.0, step=0.5)
        talla = c2.number_input("Talla (cm)", min_value=50.0, max_value=230.0, value=168.0, step=1.0)
        c3, c4 = st.columns(2)
        gluc = c3.number_input("Glucemia en ayunas (mg/dL)", min_value=0.0, max_value=600.0, value=95.0, step=1.0)
        ins = c4.number_input("Insulina basal (µUI/mL)", min_value=0.0, max_value=300.0, value=10.0, step=0.5)

        imc = peso / ((talla / 100) ** 2)
        homa = (gluc * ins) / 405 if (gluc > 0 and ins > 0) else 0.0
        m1, m2 = st.columns(2)
        m1.metric("IMC", f"{imc:.2f} kg/m²")
        m2.metric("HOMA-IR", f"{homa:.2f}")

    elif calc_tipo == "Corrección de Calcio Sérico por Albúmina":
        c1, c2 = st.columns(2)
        ca_total = c1.number_input("Calcio total sérico (mg/dL)", min_value=1.0, max_value=25.0, value=8.8, step=0.1)
        albumina = c2.number_input("Albúmina sérica (g/dL)", min_value=0.5, max_value=8.0, value=3.2, step=0.1)
        ca_corr = ca_total + 0.8 * (4.0 - albumina)
        st.metric("Calcio corregido", f"{ca_corr:.2f} mg/dL")

    elif calc_tipo == "Requerimiento Estimado de Levotiroxina (1.6 mcg/kg)":
        peso_lt4 = st.number_input("Peso corporal (kg)", min_value=10.0, max_value=250.0, value=70.0, step=0.5)
        dosis_est = peso_lt4 * 1.6
        st.metric("Dosis plena estimada (~1.6 mcg/kg/día)", f"{dosis_est:.1f} mcg/día")
        st.caption("Ajustar siempre según edad, función cardiovascular, embarazo o etiología del hipotiroidismo.")


# ==========================================
# 4. EVALUACIÓN TI-RADS TIROIDEA
# ==========================================
elif seccion == "🔬 Evaluación TI-RADS Tiroidea":
    st.title("🔬 Evaluación TI-RADS Tiroidea (ACR)")

    defaults_tirads = {
        "tr_eco_idx": 1,
        "tr_forma_idx": 0,
        "tr_marg_idx": 0,
        "tr_focos_idx": 0,
        "tr_tam_mm": 12.0,
    }
    for k, v in defaults_tirads.items():
        if k not in st.session_state:
            st.session_state[k] = v

    with st.expander("🤖 Asistente IA: Sugerir criterios ACR TI-RADS desde informe ecográfico"):
        txt_eco = st.text_area("Pegá el texto del informe ecográfico (sin datos personales)", height=100)
        arch_eco = st.file_uploader("O subí PDF / imagen del informe", type=["pdf", "png", "jpg", "jpeg"])
        if st.button("Analizar Informe con IA"):
            try:
                sug = ia_sugerir_tirads(
                    api_key=api_key,
                    modelo=modelo_ia,
                    texto_eco=txt_eco,
                    archivo_bytes=arch_eco.read() if arch_eco else None,
                    mime_type=arch_eco.type if arch_eco else None,
                )
                st.session_state["tr_eco_idx"] = max(0, min(3, sug.ecogenicidad_idx))
                st.session_state["tr_forma_idx"] = max(0, min(1, sug.forma_idx))
                st.session_state["tr_marg_idx"] = max(0, min(3, sug.margenes_idx))
                st.session_state["tr_focos_idx"] = max(0, min(3, sug.focos_idx))
                if sug.tamano_mm_detectado:
                    st.session_state["tr_tam_mm"] = float(sug.tamano_mm_detectado)
                st.success("Criterios sugeridos aplicados. Revisalos antes de confirmar.")
                st.info(sug.justificacion)
                st.rerun()
            except Exception as e:
                st.error(f"No se pudo analizar el informe: {e}")

    col_form, col_res = st.columns([1.3, 1])

    with col_form:
        conn = get_conn()
        codigos_pac = [r[0] for r in conn.execute("SELECT codigo FROM pacientes ORDER BY codigo").fetchall()]
        conn.close()
        cod_tir = st.selectbox("Paciente asociado (opcional)", [""] + codigos_pac)

        st.markdown("### 1. Composición")
        st.radio(
            "Composición",
            ["Quístico o casi quístico (+0 pts)", "Espongiforme (+0 pts)", "Mixto quístico y sólido (+1 pt)", "Sólido o casi sólido (+2 pts)"],
            index=3,
            key="tr_comp_radio",
        )

        st.markdown("### 2. Ecogenicidad")
        opc_eco = [
            ("Anecogénico (+0 pts)", 0),
            ("Hiperecogénico o Isoecogénico (+1 pt)", 1),
            ("Hipoecogénico (+2 pts)", 2),
            ("Muy hipoecogénico (+3 pts)", 3),
        ]
        sel_eco = st.radio("Ecogenicidad", [o[0] for o in opc_eco], index=st.session_state["tr_eco_idx"])
        pts_eco = dict(opc_eco)[sel_eco]

        st.markdown("### 3. Forma")
        opc_forma = [
            ("Más ancho que alto (+0 pts)", 0),
            ("Más alto que ancho (+3 pts)", 3),
        ]
        sel_forma = st.radio("Forma", [o[0] for o in opc_forma], index=st.session_state["tr_forma_idx"])
        pts_forma = dict(opc_forma)[sel_forma]

        st.markdown("### 4. Márgenes")
        opc_marg = [
            ("Liso (+0 pts)", 0),
            ("Indefinido (+0 pts)", 0),
            ("Lobulado e irregular (+2 pts)", 2),
            ("Extensión extratiroidea (+3 pts)", 3),
        ]
        sel_marg = st.radio("Márgenes", [o[0] for o in opc_marg], index=st.session_state["tr_marg_idx"])
        pts_marg = dict(opc_marg)[sel_marg]

        st.markdown("### 5. Focos Ecogénicos")
        opc_focos = [
            ("Ninguno / Cola de cometa (+0 pts)", 0),
            ("Macrocalcificaciones (+1 pt)", 1),
            ("Calcificaciones periféricas en cáscara (+2 pts)", 2),
            ("Focos puntiformes ecogénicos (+3 pts)", 3),
        ]
        sel_focos = st.radio("Focos Ecogénicos", [o[0] for o in opc_focos], index=st.session_state["tr_focos_idx"])
        pts_focos = dict(opc_focos)[sel_focos]

        tam_mm = st.number_input("Tamaño mayor del nódulo (mm)", min_value=0.0, max_value=150.0, value=float(st.session_state["tr_tam_mm"]), step=0.5)

    with col_res:
        st.subheader("Resultado ACR TI-RADS")
        total_pts, categoria, umbral_paaf, paaf_ind, conducta = calcular_tirads_acr(
            pts_eco, pts_forma, pts_marg, pts_focos, tam_mm
        )

        st.metric("Puntaje total", f"{total_pts} pts")
        st.markdown(f"### {categoria}")
        st.write(conducta)

        if umbral_paaf is not None:
            st.write(f"**Umbral de PAAF ACR:** >= {umbral_paaf:.0f} mm")
            if paaf_ind is True:
                st.warning(f"Nódulo de {tam_mm} mm alcanza o supera el umbral de {umbral_paaf:.0f} mm para considerar PAAF.")
            elif paaf_ind is False:
                st.info(f"Nódulo de {tam_mm} mm por debajo del umbral de PAAF ({umbral_paaf:.0f} mm).")

        if st.button("Guardar Evaluación TI-RADS", type="primary", use_container_width=True):
            detalle = {
                "ecogenicidad": sel_eco,
                "forma": sel_forma,
                "margenes": sel_marg,
                "focos": sel_focos,
            }
            conn = get_conn()
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO evaluaciones_tirads (codigo_paciente, fecha, tamano_mm, puntos_total, categoria_tirads, conducta_sugerida, detalle_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cod_tir if cod_tir else None,
                    datetime.now().strftime("%Y-%m-%d %H:%M"),
                    tam_mm,
                    total_pts,
                    categoria,
                    conducta,
                    json.dumps(detalle, ensure_ascii=False),
                ),
            )
            conn.commit()
            conn.close()
            st.success("Evaluación TI-RADS guardada.")


# ==========================================
# 5. IMPORTAR / EXPORTAR DATOS
# ==========================================
elif seccion == "📁 Importar / Exportar Datos":
    st.title("📁 Importar / Exportar Datos")

    conn = get_conn()
    df_p = pd.read_sql_query("SELECT * FROM pacientes", conn)
    df_c = pd.read_sql_query("SELECT * FROM consultas", conn)
    df_t = pd.read_sql_query("SELECT * FROM evaluaciones_tirads", conn)
    conn.close()

    st.subheader("Exportar tablas a CSV")
    e1, e2, e3 = st.columns(3)
    e1.download_button("Descargar Pacientes (CSV)", df_p.to_csv(index=False).encode("utf-8"), "pacientes.csv", "text/csv", use_container_width=True)
    e2.download_button("Descargar Consultas (CSV)", df_c.to_csv(index=False).encode("utf-8"), "consultas.csv", "text/csv", use_container_width=True)
    e3.download_button("Descargar TI-RADS (CSV)", df_t.to_csv(index=False).encode("utf-8"), "tirads.csv", "text/csv", use_container_width=True)

    st.divider()
    st.subheader("Importar Pacientes desde CSV")
    st.caption("Columnas esperadas: `codigo, edad, sexo, diagnostico_principal, medicacion_actual, notas_base`")
    archivo_imp = st.file_uploader("Seleccionar CSV de pacientes", type=["csv"])
    if archivo_imp and st.button("Importar CSV", type="primary"):
        try:
            df_imp = pd.read_csv(archivo_imp)
            requeridas = {"codigo"}
            if not requeridas.issubset(set(df_imp.columns)):
                st.error("El CSV debe incluir al menos la columna `codigo`.")
            else:
                conn = get_conn()
                cur = conn.cursor()
                for _, row in df_imp.iterrows():
                    cur.execute(
                        """
                        INSERT INTO pacientes (codigo, edad, sexo, diagnostico_principal, medicacion_actual, notas_base, creado_en)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(codigo) DO UPDATE SET
                            edad=excluded.edad,
                            sexo=excluded.sexo,
                            diagnostico_principal=excluded.diagnostico_principal,
                            medicacion_actual=excluded.medicacion_actual,
                            notas_base=excluded.notas_base
                        """,
                        (
                            str(row.get("codigo", "")).strip(),
                            int(row["edad"]) if pd.notna(row.get("edad")) else None,
                            str(row.get("sexo", "")),
                            str(row.get("diagnostico_principal", "")),
                            str(row.get("medicacion_actual", "")),
                            str(row.get("notas_base", "")),
                            datetime.now().strftime("%Y-%m-%d %H:%M"),
                        ),
                    )
                conn.commit()
                conn.close()
                st.success(f"Se procesaron {len(df_imp)} filas de pacientes.")
        except Exception as e:
            st.error(f"Error al importar CSV: {e}")
