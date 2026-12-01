"""
Testes das regras do funil e da pontuação, rodando sobre os dados fictícios de exemplo/.

Em vez de fixar números (que mudam se o gerador mudar), os testes conferem as regras:
cada empresa da lista final precisa cumprir todos os critérios do ICP, e a pontuação
precisa bater com a fórmula do config.

Uso:  python3 -m unittest discover -s tests -v
"""
import copy
import csv
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import unittest

AQUI = os.path.dirname(os.path.abspath(__file__))
RAIZ = os.path.dirname(AQUI)
sys.path.insert(0, RAIZ)

import pipeline  # noqa: E402
from pipeline import tomllib  # noqa: E402


def carregar(nome):
    with open(os.path.join(RAIZ, nome), "rb") as f:
        return tomllib.load(f)


def normalizar(texto):
    sem_acento = unicodedata.normalize("NFD", texto or "")
    return "".join(c for c in sem_acento if unicodedata.category(c) != "Mn").upper()


def linhas(con, sql):
    cur = con.execute(sql)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


class TestModoMultidisciplinar(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = carregar("config.toml")
        cls.con, cls.modo = pipeline.construir(cls.cfg)
        cls.lista = linhas(cls.con, "SELECT * FROM lista_priorizada")

    def test_modo(self):
        self.assertEqual(self.modo, "multidisciplinar")

    def test_lista_nao_vazia(self):
        self.assertGreater(len(self.lista), 0)

    def test_funil_nunca_cresce(self):
        n = [r["empresas"] for r in linhas(self.con, "SELECT empresas FROM funil ORDER BY etapa")]
        self.assertEqual(n, sorted(n, reverse=True), f"funil fora de ordem: {n}")

    def test_todas_cumprem_o_icp(self):
        icp = self.cfg["icp"]
        palavras = re.compile(r"\b(" + "|".join(icp["palavras_nome"]) + ")")
        for r in self.lista:
            with self.subTest(cnpj=r["cnpj"]):
                self.assertEqual(r["situacao_cadastral"], "02")
                self.assertEqual(r["uf"], icp["uf"])
                self.assertIn(r["nm_municipio"], icp["municipios"])
                self.assertGreaterEqual(r["n_cnaes_icp"], icp["min_cnaes_icp"])
                if icp["exigir_qsa"]:
                    self.assertGreater(r["n_socios"], 0)
                nome = normalizar(f"{r['razao_social']} {r['nome_fantasia']}")
                self.assertRegex(nome, palavras)

    def test_pontuacao_bate_com_a_formula(self):
        p = self.cfg["pontuacao"]
        nicho = re.compile("(" + "|".join(p["palavras_nicho"]) + ")")
        multi = re.compile("(" + "|".join(p["palavras_multi"]) + ")")
        for r in self.lista:
            nome = r["nome_busca"]
            esperado = (r["n_cnaes_icp"] * p["peso_por_cnae_icp"]
                        + min(r["n_socios"], p["max_pontos_socios"])
                        + (p["pontos_nicho"] if nicho.search(nome) else 0)
                        + (p["pontos_multi"] if multi.search(nome) else 0)
                        + (p["pontos_capital"] if (r["capital_social"] or 0) >= p["capital_minimo"] else 0))
            with self.subTest(cnpj=r["cnpj"]):
                self.assertEqual(r["pontuacao"], esperado)

    def test_posicao_segue_a_pontuacao(self):
        for grupo in ("sede", "demais"):
            pts = [r["pontuacao"] for r in sorted(
                (r for r in self.lista if r["grupo"] == grupo), key=lambda r: r["posicao"])]
            self.assertEqual(pts, sorted(pts, reverse=True), grupo)

    def test_limite_por_grupo(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["saida"]["top_capital"], cfg["saida"]["top_demais"] = 2, 3
        con, _ = pipeline.construir(cfg)
        por_grupo = dict(con.execute(
            "SELECT grupo, count(*) FROM lista_priorizada GROUP BY grupo").fetchall())
        self.assertLessEqual(por_grupo.get("sede", 0), 2)
        self.assertLessEqual(por_grupo.get("demais", 0), 3)


class TestModoTEA(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = carregar("config_tea_brasil.toml")
        cls.con, cls.modo = pipeline.construir(cls.cfg)
        cls.lista = linhas(cls.con, "SELECT * FROM lista_priorizada")

    def test_modo(self):
        self.assertEqual(self.modo, "tea")

    def test_lista_nao_vazia(self):
        self.assertGreater(len(self.lista), 0)

    def test_funil_nunca_cresce(self):
        n = [r["empresas"] for r in linhas(self.con, "SELECT empresas FROM funil ORDER BY etapa")]
        self.assertEqual(n, sorted(n, reverse=True), f"funil fora de ordem: {n}")

    def test_perfis_respeitam_as_regras(self):
        seg = self.cfg["segmento"]
        fortes = re.compile("(" + "|".join(seg["palavras_fortes"]) + ")")
        infantis = re.compile("(" + "|".join(seg["palavras_infantis"]) + ")")
        exclusao = re.compile("(" + "|".join(seg["palavras_exclusao"]) + ")")
        for r in self.lista:
            nome = r["nome_busca"]
            with self.subTest(cnpj=r["cnpj"], perfil=r["perfil"]):
                self.assertFalse(r["natureza_juridica"].startswith("1"), "órgão público")
                self.assertNotIn(r["natureza_juridica"], seg["naturezas_excluidas"])
                if exclusao.search(nome):
                    self.assertRegex(nome, fortes, "nome fora do perfil sem palavra forte")
                if r["perfil"].startswith("A"):
                    self.assertRegex(nome, fortes)
                else:
                    self.assertRegex(nome, infantis)
                    self.assertTrue({"8650005", "8650006"} & set(r["cnaes"]), "perfil B sem TO/fono")

    def test_pontuacao_bate_com_a_formula(self):
        p = self.cfg["pontuacao"]
        for r in self.lista:
            cnaes = set(r["cnaes"])
            esperado = ((p["pontos_perfil_a"] if r["perfil"].startswith("A") else p["pontos_perfil_b"])
                        + len(r["cnaes_terapia_empresa"]) * p["pontos_por_terapia"]
                        + (p["pontos_to_e_fono"] if {"8650005", "8650006"} <= cnaes else 0)
                        + min(r["n_socios"], p["max_pontos_socios"])
                        + (p["pontos_capital"] if (r["capital_social"] or 0) >= p["capital_minimo"] else 0))
            with self.subTest(cnpj=r["cnpj"]):
                self.assertEqual(r["pontuacao"], esperado)

    def test_limite_por_uf(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["saida"]["top_por_uf"] = 1
        con, _ = pipeline.construir(cfg)
        maximo = con.execute("SELECT max(c) FROM (SELECT count(*) c FROM lista_priorizada GROUP BY uf)").fetchone()[0]
        self.assertEqual(maximo, 1)


class TestPrivacidade(unittest.TestCase):
    """LGPD: nome de sócio nunca sai; contato só sai se o config pedir."""

    def gerar(self, config, incluir_contatos):
        cfg = carregar(config)
        cfg["saida"]["incluir_contatos"] = incluir_contatos
        con, modo = pipeline.construir(cfg)
        pasta = tempfile.mkdtemp()
        pipeline.gravar_saida(con, cfg, modo, pasta)
        with open(os.path.join(pasta, "lista_priorizada.csv"), encoding="utf-8") as f:
            return f.read()

    def test_sem_nome_de_socio_e_sem_contato_por_padrao(self):
        for config in ("config.toml", "config_tea_brasil.toml"):
            with self.subTest(config=config):
                texto = self.gerar(config, incluir_contatos=False)
                cabecalho = next(csv.reader([texto.splitlines()[0]], delimiter=";"))
                self.assertNotIn("telefone_1", cabecalho)
                self.assertNotIn("email", cabecalho)
                self.assertNotIn("SOCIO FICTICIO", texto)

    def test_contato_so_com_opt_in(self):
        texto = self.gerar("config.toml", incluir_contatos=True)
        self.assertIn("email", texto.splitlines()[0])
        self.assertNotIn("SOCIO FICTICIO", texto)


class TestUtilidades(unittest.TestCase):
    def test_sql_literal(self):
        self.assertEqual(pipeline.sql_literal(True), "true")
        self.assertEqual(pipeline.sql_literal(3), "3")
        self.assertEqual(pipeline.sql_literal("D'ÁVILA"), "'D''ÁVILA'")
        self.assertEqual(pipeline.sql_literal(["A", "B"]), "['A', 'B']")

    def test_dados_de_exemplo_sao_reproduziveis(self):
        """O gerador usa seed fixa: rodar de novo produz exatamente os arquivos versionados."""
        pasta = os.path.join(RAIZ, "exemplo")

        def ler(nome):
            with open(os.path.join(pasta, nome), "rb") as f:
                return f.read()

        antes = {n: ler(n) for n in os.listdir(pasta) if n.startswith("K3241")}
        subprocess.run([sys.executable, os.path.join(pasta, "gerar_exemplo.py")], check=True, capture_output=True)
        depois = {n: ler(n) for n in antes}
        self.assertEqual(antes, depois)


if __name__ == "__main__":
    unittest.main()
