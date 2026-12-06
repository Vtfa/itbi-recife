import os
import json
import urllib.request
import unicodedata
import pandas as pd
import numpy as np

try:
    from scripts.criar_banco_sqlite import safe_to_csv
except ImportError:
    from criar_banco_sqlite import safe_to_csv

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INPUT_CONSOLIDATED = os.path.join(BASE_DIR, "data", "processed", "itbi_consolidado.csv")
OUTPUT_CONSOLIDATED = os.path.join(BASE_DIR, "data", "processed", "itbi_consolidado_corrigido.csv")
OUTPUT_BAIRRO_PRIVATIVO = os.path.join(BASE_DIR, "data", "processed", "preco_m2_privativo_por_bairro.csv")
OUTPUT_ANUAL_PRIVATIVO = os.path.join(BASE_DIR, "data", "processed", "preco_m2_privativo_por_bairro_e_ano.csv")

def get_ipca_series():
    """Busca a série histórica do IPCA mensal (SGS 433) no Banco Central, com fallback local."""
    print("Buscando série do IPCA no Banco Central do Brasil...")
    url = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.433/dados?formato=json"
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode('utf-8'))

        df_ipca = pd.DataFrame(data)
        df_ipca['data'] = pd.to_datetime(df_ipca['data'], format='%d/%m/%Y')
        df_ipca['valor'] = pd.to_numeric(df_ipca['valor'], errors='coerce') / 100.0
        df_ipca['ano_mes'] = df_ipca['data'].dt.strftime('%Y-%m')
        df_ipca = df_ipca.sort_values('data').reset_index(drop=True)

        df_ipca['indice_acumulado'] = (1.0 + df_ipca['valor']).cumprod()
        ultimo_indice = df_ipca['indice_acumulado'].iloc[-1]
        df_ipca['fator_correcao'] = ultimo_indice / df_ipca['indice_acumulado']

        return dict(zip(df_ipca['ano_mes'], df_ipca['fator_correcao']))
    except Exception as e:
        print(f"[AVISO] Falha ao consultar API do BCB ({e}). Reutilizando fatores IPCA locais...")
        if os.path.exists(OUTPUT_CONSOLIDATED):
            prev = pd.read_csv(
                OUTPUT_CONSOLIDATED,
                sep=';',
                encoding='utf-8-sig',
                usecols=['ano_mes_transacao', 'fator_ipca'],
                low_memory=False,
            ).dropna()
            return dict(zip(prev['ano_mes_transacao'].astype(str), pd.to_numeric(prev['fator_ipca'], errors='coerce')))
        raise


def normalize_text(text):
    if pd.isna(text):
        return 'DESCONHECIDO'
    nfkd = unicodedata.normalize('NFKD', str(text))
    clean = ''.join([c for c in nfkd if not unicodedata.combining(c)]).strip().upper()
    return clean.title()


def parse_pt_float_series(series):
    """Converte série textual numérica no padrão PT-BR/misto para float de forma vetorizada."""
    s_str = series.fillna('').astype(str).str.strip()
    both = s_str.str.contains(',', regex=False) & s_str.str.contains('.', regex=False)
    s_clean = np.where(
        both,
        s_str.str.replace('.', '', regex=False).str.replace(',', '.', regex=False),
        s_str.str.replace(',', '.', regex=False),
    )
    return pd.to_numeric(pd.Series(s_clean, index=series.index), errors='coerce')


def calcular_fator_area_privativa(df):
    """
    Estima a razão (Área Privativa / Área Construída Total Cadastral) calibrada empiricamente
    contra plantas reais de edifícios do Recife (1975–2026) e diretrizes da ABNT NBR 12.721:

    1. Apartamentos residenciais:
       - Modela conjuntamente padrão construtivo, época (ano_construcao), porte da unidade
         (sobrecarga fixa de garagem/circulação em studios e flats) e regime de conjuntos
         populares/MCMV sem edifício-garagem coberto.
       - Transições lineares por partes garantem monotonicidade estrita na área estimada.
    2. Salas comerciais:
       - Diferencia prédios comerciais antigos sem garagem (<1995: ~82%), transição (1995-2007: ~62%)
         e empresariais modernos com edifício-garagem rotativo (>=2008 Superior: ~52% a 60%).
    3. Imóveis autônomos / monousuário (Casa, Mocambo, Galpão, Hospital, Indústria, Escola, Posto,
       Loja de rua e Edificação Especial com fração autônoma):
       - Fator 1,00 (sem rateio fictício de condomínio), reservando fatores reduzidos apenas
         para unidades inseridas em condomínios comerciais, flats hoteleiros ou vagas avulsas.
    """
    tipo = df['tipo_imovel'].fillna('').astype(str).str.upper().str.strip()
    padrao = df['padrao_acabamento'].fillna('').astype(str).str.upper().str.strip()
    comp = df['complemento'].fillna('').astype(str).str.upper().str.strip()

    a_tot = df['area_total_cadastral'].fillna(0.0)
    a_terr = df['area_terreno_num'].fillna(0.0)
    frac = df['fracao_ideal_num']
    val_corr = df['valor_avaliacao_corrigido'].fillna(0.0)

    ano_c = pd.to_numeric(df['ano_construcao'], errors='coerce')
    ano_arq = pd.to_numeric(df['ano_arquivo'], errors='coerce').fillna(2020)
    ano_eff = pd.Series(
        np.where((ano_c >= 1900) & (ano_c <= 2035), ano_c, np.where(ano_arq >= 2020, 2012, 2000)),
        index=df.index,
    )

    is_apt = tipo.str.contains('APART', na=False)
    is_sup = padrao.str.contains('SUPERIOR|FINO|LUXO', regex=True, na=False)
    is_sim = padrao.str.contains('SIMPLES|POPULAR|RUSTICO', regex=True, na=False)
    is_flat_kw = comp.str.contains(
        r'\bFLAT\b|\bSTUDIO\b|\bSTUDIOS\b|BEACH CLASS|\bTOLIVE\b|\bLOFT\b|ROOFTOP|HOME SERVICE',
        regex=True,
        na=False,
    )

    # Conjuntos habitacionais / MCMV compactos sem garagem coberta (vagas descobertas não entram na área construída)
    is_mcmv_sem_garagem = (
        is_apt
        & (ano_eff >= 2008)
        & (a_tot < 58.0)
        & ((a_terr >= 2800.0) | (frac.notna() & (frac > 0) & (frac <= 0.0035)))
        & (val_corr > 0)
        & (val_corr <= 300000.0)
        & (~is_flat_kw)
    )

    # Apartamentos por padrão e época construtiva
    f_sim = np.where(ano_eff < 1998, 0.88, 0.78)
    f_med = np.where(
        ano_eff < 1990,
        0.84,
        np.where(ano_eff <= 2007, 0.69, np.interp(a_tot, [55.0, 95.0], [0.62, 0.65])),
    )
    f_sup = np.where(
        ano_eff < 1990,
        0.67,
        np.where(
            ano_eff <= 2007,
            np.interp(a_tot, [65.0, 110.0], [0.58, 0.63]),
            np.interp(a_tot, [50.0, 80.0, 280.0, 460.0], [0.57, 0.61, 0.61, 0.57]),
        ),
    )

    f_apt = np.where(is_sup, f_sup, np.where(is_sim, f_sim, f_med))
    f_apt = np.where(is_mcmv_sem_garagem, 0.78, f_apt)
    f_apt = np.where(
        is_flat_kw & (ano_eff >= 1995) & (a_tot <= 115.0),
        np.minimum(f_apt, np.interp(a_tot, [75.0, 115.0], [0.56, 0.61])),
        f_apt,
    )

    fator = np.where(is_apt, f_apt, 1.00)

    # Salas e conjuntos comerciais
    is_sala = tipo.str.contains('SALA|CONJ', regex=True, na=False)
    f_sala = np.where(
        ano_eff < 1995,
        0.82,
        np.where(
            ano_eff <= 2007,
            0.62,
            np.where(is_sup, np.interp(a_tot, [120.0, 300.0], [0.52, 0.60]), 0.68),
        ),
    )
    fator = np.where(is_sala, f_sala, fator)

    # Unidades comerciais em centros/galerias, flats hoteleiros e vagas avulsas
    fator = np.where(tipo.str.contains('CENTRO COMERCIAL', na=False), 0.75, fator)
    is_condo_shop = (
        tipo.str.contains('LOJA|FINANCEIRA|ESPECIAL', regex=True, na=False)
        & frac.notna()
        & (frac > 0)
        & (frac < 0.25)
        & (a_tot <= 500.0)
    )
    fator = np.where(is_condo_shop, 0.78, fator)

    is_hotel_flat = tipo.str.contains('HOTEL', na=False) & frac.notna() & (frac > 0) & (frac < 0.25)
    fator = np.where(is_hotel_flat, 0.55, fator)

    is_garagem_unit = (
        tipo.str.contains('GARAGEM', na=False) & frac.notna() & (frac > 0) & (frac < 0.25) & (a_tot <= 80.0)
    )
    fator = np.where(is_garagem_unit, 0.55, fator)

    return np.round(fator, 4)


def identificar_elegibilidade_m2(df):
    """
    Marca registros representativos para médias/medianas de R$/m² construído (edifícios e bairros),
    excluindo:
    - Vagas de garagem avulsas e frações puras de terreno;
    - Aquisições de grandes glebas/terrenos para demolição/incorporação (onde o preço reflete o lote);
    - Transferências de fração parcial de unidade (ex.: meação/inventário < 45% da mediana do próprio prédio)
      ou anomalias cadastrais extremas (> 2,5x a mediana do prédio).
    """
    tipo = df['tipo_imovel'].fillna('').astype(str).str.upper().str.strip()
    comp = df['complemento'].fillna('').astype(str).str.upper().str.strip()
    a_tot = df['area_total_cadastral'].fillna(0.0)
    a_terr = df['area_terreno_num'].fillna(0.0)
    frac = df['fracao_ideal_num']
    m2 = df['preco_m2_privativo_corrigido']
    val_corr = df['valor_avaliacao_corrigido'].fillna(0.0)

    is_apt_or_sala = tipo.str.contains('APART|SALA|CONJ|CENTRO COMERCIAL', regex=True, na=False)

    is_garagem_ou_terreno = tipo.str.contains('GARAGEM|TERRENO', regex=True, na=False) | (
        comp.str.match(r'^(VAGA|GARAGEM|BOX)\b', na=False) & (a_tot < 60.0)
    )
    is_gleba_terreno = (
        (~is_apt_or_sala)
        & (comp == '')
        & (frac.fillna(1.0) >= 0.75)
        & (a_terr >= 1000.0)
        & (a_terr >= 4.0 * a_tot)
    )

    base_valid = (
        (~is_garagem_ou_terreno)
        & (~is_gleba_terreno)
        & (df['area_privativa_estimada'] >= 12.0)
        & (val_corr >= 20000.0)
        & m2.between(800.0, 45000.0)
    )

    num_clean = (
        df['numero']
        .fillna('')
        .astype(str)
        .str.strip()
        .str.replace(r'\.0$', '', regex=True)
        .replace({'': 'S/N', 'nan': 'S/N', 'None': 'S/N'})
    )
    bldg_key = (
        df['cod_logradouro'].astype(str)
        + '|'
        + num_clean
        + '|'
        + df['bairro_padronizado'].astype(str)
    )

    valid_sub = pd.DataFrame({'_bkey': bldg_key.loc[base_valid], 'm2': m2.loc[base_valid]})
    b_stats = valid_sub.groupby('_bkey')['m2'].agg(['count', 'median'])
    b_med_map = b_stats.loc[b_stats['count'] >= 5, 'median']
    row_bmed = bldg_key.map(b_med_map)

    intra_outlier = row_bmed.notna() & ((m2 < 0.45 * row_bmed) | (m2 > 2.5 * row_bmed))
    return (base_valid & (~intra_outlier)).astype(int)


def main(save_csv=True):
    fator_map = get_ipca_series()

    print(f"Carregando {INPUT_CONSOLIDATED}...")
    df = pd.read_csv(
        INPUT_CONSOLIDATED,
        sep=';',
        encoding='utf-8-sig',
        low_memory=False,
        dtype={'numero': str, 'complemento': str},
    )

    # Preservar coordenadas originais da Prefeitura para tornar a recuperação espacial idempotente
    df['latitude_original'] = pd.to_numeric(df['latitude'], errors='coerce')
    df['longitude_original'] = pd.to_numeric(df['longitude'], errors='coerce')

    df['valor_num'] = parse_pt_float_series(df['valor_avaliacao'])
    df['area_total_cadastral'] = parse_pt_float_series(df['area_construida'])
    df['area_terreno_num'] = parse_pt_float_series(df['area_terreno'])
    df['fracao_ideal_num'] = parse_pt_float_series(df['fracao_ideal'])
    df['bairro_padronizado'] = df['bairro'].apply(normalize_text)

    # 1. Correção IPCA
    df['ano_mes_transacao'] = df['data_transacao'].astype(str).str.slice(0, 7)
    df['fator_ipca'] = df['ano_mes_transacao'].map(fator_map).fillna(1.0)
    df['valor_avaliacao_corrigido'] = (df['valor_num'] * df['fator_ipca']).round(2)

    # 2. Estimativa calibrada de Área Privativa
    df['fator_area_privativa'] = calcular_fator_area_privativa(df)
    df['area_privativa_estimada'] = (df['area_total_cadastral'] * df['fator_area_privativa']).round(2)

    # 3. Métricas de Preço por m² (protegendo divisões por zero)
    area_tot_safe = df['area_total_cadastral'].where(df['area_total_cadastral'] > 0, np.nan)
    area_priv_safe = df['area_privativa_estimada'].where(df['area_privativa_estimada'] > 0, np.nan)

    df['preco_m2_total_nominal'] = (df['valor_num'] / area_tot_safe).round(2)
    df['preco_m2_total_corrigido'] = (df['valor_avaliacao_corrigido'] / area_tot_safe).round(2)
    df['preco_m2_privativo_nominal'] = (df['valor_num'] / area_priv_safe).round(2)
    df['preco_m2_privativo_corrigido'] = (df['valor_avaliacao_corrigido'] / area_priv_safe).round(2)

    # 4. Flag de elegibilidade para estatísticas agregadas de m² (remove garagens avulsas, glebas e meações)
    df['elegivel_estatistica_m2'] = identificar_elegibilidade_m2(df)

    # Remover colunas auxiliares temporárias para manter compatibilidade limpa do schema
    df.drop(columns=['area_terreno_num', 'fracao_ideal_num'], inplace=True)

    if save_csv:
        print(f"Salvando dataset consolidado com todas as correções em {OUTPUT_CONSOLIDATED}...")
        safe_to_csv(df, OUTPUT_CONSOLIDATED)

    valid_filtered = df[df['elegivel_estatistica_m2'] == 1].copy()
    
    # Agrupamento consolidado por bairro
    bairro_stats = valid_filtered.groupby('bairro_padronizado').agg(
        total_transacoes=('preco_m2_privativo_corrigido', 'count'),
        m2_privativo_medio=('preco_m2_privativo_corrigido', 'mean'),
        m2_privativo_mediana=('preco_m2_privativo_corrigido', 'median'),
        m2_total_medio_corrigido=('preco_m2_total_corrigido', 'mean'),
        m2_privativo_nominal_medio=('preco_m2_privativo_nominal', 'mean'),
        m2_privativo_desvio_padrao=('preco_m2_privativo_corrigido', 'std'),
        area_privativa_media=('area_privativa_estimada', 'mean'),
        valor_medio_corrigido=('valor_avaliacao_corrigido', 'mean')
    ).reset_index()
    
    # Normalização Min-Max (0 a 100) baseada no m2 privativo médio
    min_m2 = bairro_stats['m2_privativo_medio'].min()
    max_m2 = bairro_stats['m2_privativo_medio'].max()
    bairro_stats['indice_normalizado_0_100'] = ((bairro_stats['m2_privativo_medio'] - min_m2) / (max_m2 - min_m2)) * 100
    
    # Normalização Z-score
    mean_m2 = bairro_stats['m2_privativo_medio'].mean()
    std_m2 = bairro_stats['m2_privativo_medio'].std()
    bairro_stats['z_score'] = (bairro_stats['m2_privativo_medio'] - mean_m2) / std_m2
    
    bairro_stats = bairro_stats.sort_values('m2_privativo_medio', ascending=False).reset_index(drop=True)
    bairro_stats['ranking'] = range(1, len(bairro_stats) + 1)
    
    col_order = [
        'ranking', 'bairro_padronizado', 'total_transacoes',
        'm2_privativo_medio', 'm2_privativo_mediana', 'm2_total_medio_corrigido',
        'indice_normalizado_0_100', 'z_score', 'area_privativa_media', 'valor_medio_corrigido'
    ]
    bairro_stats = bairro_stats[col_order]
    
    for c in ['m2_privativo_medio', 'm2_privativo_mediana', 'm2_total_medio_corrigido', 'indice_normalizado_0_100', 'z_score', 'area_privativa_media', 'valor_medio_corrigido']:
        bairro_stats[c] = bairro_stats[c].round(2)
        
    safe_to_csv(bairro_stats, OUTPUT_BAIRRO_PRIVATIVO)
    print(f"Tabela por bairro salva em: {OUTPUT_BAIRRO_PRIVATIVO}")
    
    # Série anual por bairro
    anual_stats = valid_filtered.groupby(['bairro_padronizado', 'ano_arquivo']).agg(
        total_transacoes=('preco_m2_privativo_corrigido', 'count'),
        m2_privativo_medio=('preco_m2_privativo_corrigido', 'mean'),
        m2_privativo_mediana=('preco_m2_privativo_corrigido', 'median')
    ).reset_index()
    
    anual_stats['m2_privativo_medio'] = anual_stats['m2_privativo_medio'].round(2)
    anual_stats['m2_privativo_mediana'] = anual_stats['m2_privativo_mediana'].round(2)
    safe_to_csv(anual_stats, OUTPUT_ANUAL_PRIVATIVO)
    print(f"Série anual salva em: {OUTPUT_ANUAL_PRIVATIVO}")
    return df

if __name__ == "__main__":
    main()
