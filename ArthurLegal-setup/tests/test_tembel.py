"""Tembel başlatıcı (istemci/tembel.py): tanıtım kayıttan, gerçek sunucu ilk çağrıda.

Sahte bir MCP sunucusu (yalnız standart kütüphane) her açılışta sayaç dosyasına bir satır yazar; böylece
gerçek sunucunun ne zaman açıldığı ölçülür.
"""
from __future__ import annotations

import json
import os
import queue
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

BURASI = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BURASI / "istemci"))

import claude_ayari  # noqa: E402
import tembel  # noqa: E402

SAHTE = textwrap.dedent('''
    import json, os, sys, time
    open(os.environ["SAYAC"], "a").write("x")
    time.sleep(float(os.environ.get("GECIKME", "0")))
    araclar = [{"name": n, "inputSchema": {"type": "object"}} for n in os.environ.get("ARACLAR", "a").split(",")]
    for satir in sys.stdin:
        m = json.loads(satir)
        y, k = m.get("method"), m.get("id")
        if k is None:
            continue
        if y == "initialize":
            s = {"protocolVersion": m["params"]["protocolVersion"], "serverInfo": {"name": "sahte", "version": "1"},
                 "capabilities": {"tools": {}, "prompts": {}}, "instructions": "sahte talimat"}
        elif y == "tools/list":
            s = {"tools": araclar}
        elif y == "prompts/list":
            s = {"prompts": []}
        elif y == "tools/call":
            s = {"content": [{"type": "text", "text": "cevap:" + m["params"]["name"]}]}
        else:
            print(json.dumps({"jsonrpc": "2.0", "id": k, "error": {"code": -32601, "message": "yok"}}), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": k, "result": s}), flush=True)
''')

INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "claude-ai", "version": "1"}}


class Oturum:
    """Başlatıcıyı ayrı iş parçacığında çalıştırır; istemci tarafını borularla taklit eder."""

    def __init__(self, t: Path, ortam: dict):
        os.environ.update(ortam)
        g_oku, self.g_yaz = os.pipe()
        c_oku, c_yaz = os.pipe()
        self.giris = os.fdopen(self.g_yaz, "wb")
        self.cikis = os.fdopen(c_oku, "rb")
        self.t = tembel.Tembel("sahte", ["--ui-ile"], komut=[sys.executable, str(t / "sahte.py")],
                               giris=os.fdopen(g_oku, "rb"), cikis=os.fdopen(c_yaz, "wb"), onbellek_dizini=t / "kayit")
        self.gelen = queue.Queue()
        threading.Thread(target=self.t.calistir, daemon=True).start()
        threading.Thread(target=self._oku, daemon=True).start()

    def _oku(self):
        for satir in iter(self.cikis.readline, b""):
            self.gelen.put(json.loads(satir))

    def gonder(self, m):
        self.giris.write(json.dumps(m).encode() + b"\n")
        self.giris.flush()

    def bekle(self, kosul, sure=15):
        son = time.time() + sure
        while time.time() < son:
            try:
                m = self.gelen.get(timeout=0.2)
            except queue.Empty:
                continue
            if kosul(m):
                return m
        raise AssertionError("beklenen mesaj gelmedi")

    def istek(self, kimlik, yontem, params=None):
        m = {"jsonrpc": "2.0", "id": kimlik, "method": yontem}
        if params is not None:
            m["params"] = params
        self.gonder(m)
        return self.bekle(lambda x: x.get("id") == kimlik)

    def acilis(self):
        ini = self.istek(1, "initialize", INIT)
        self.gonder({"jsonrpc": "2.0", "method": "notifications/initialized"})
        araclar = self.istek(2, "tools/list")
        istemler = self.istek(3, "prompts/list")
        return ini, araclar, istemler

    def kapat(self):
        self.giris.close()


class TembelTest(unittest.TestCase):
    def setUp(self):
        self.gecici = tempfile.TemporaryDirectory()
        self.t = Path(self.gecici.name)
        (self.t / "sahte.py").write_text(SAHTE, encoding="utf-8")
        self.sayac = self.t / "sayac.txt"
        self.ortam = {"SAYAC": str(self.sayac), "GECIKME": "0", "ARACLAR": "a"}
        self.eski = {k: os.environ.get(k) for k in self.ortam}

    def tearDown(self):
        for k, v in self.eski.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.gecici.cleanup()

    def acilis_sayisi(self):
        return len(self.sayac.read_text()) if self.sayac.exists() else 0

    def ilk_acilis(self):
        o = Oturum(self.t, self.ortam)
        ini, araclar, _ = o.acilis()
        o.kapat()
        return ini, araclar

    def test_kayit_yokken_gercek_sunucu_hemen_acilir_ve_kayit_yazilir(self):
        ini, araclar = self.ilk_acilis()
        self.assertEqual(ini["result"]["serverInfo"]["name"], "sahte")
        self.assertEqual([a["name"] for a in araclar["result"]["tools"]], ["a"])
        self.assertEqual(self.acilis_sayisi(), 1)
        kayit = json.loads((self.t / "kayit" / "sahte.json").read_text(encoding="utf-8"))
        ist = kayit["istemciler"]["2025-06-18|claude-ai"]
        self.assertIn("tools/list", ist["listeler"])
        self.assertIn("prompts/list", ist["listeler"])

    def test_kayit_varken_tanitim_sunucusuz_ilk_cagrida_acilir(self):
        self.ilk_acilis()
        o = Oturum(self.t, self.ortam)
        ini, araclar, istemler = o.acilis()
        self.assertEqual(ini["result"]["instructions"], "sahte talimat")
        self.assertEqual([a["name"] for a in araclar["result"]["tools"]], ["a"])
        self.assertEqual(istemler["result"], {"prompts": []})
        self.assertEqual(o.istek(4, "ping")["result"], {})
        self.assertEqual(self.acilis_sayisi(), 1, "tanıtım için gerçek sunucu açılmamalı")
        cevap = o.istek(5, "tools/call", {"name": "a", "arguments": {}})
        self.assertEqual(cevap["result"]["content"][0]["text"], "cevap:a")
        self.assertEqual(self.acilis_sayisi(), 2)
        cevap = o.istek(6, "tools/call", {"name": "a", "arguments": {}})
        self.assertEqual(cevap["result"]["content"][0]["text"], "cevap:a")
        self.assertEqual(self.acilis_sayisi(), 2, "ikinci çağrı aynı süreci kullanmalı")
        o.kapat()

    def test_liste_degisince_kayit_yenilenir_ve_bildirilir(self):
        self.ilk_acilis()
        self.ortam["ARACLAR"] = "a,b"
        o = Oturum(self.t, self.ortam)
        _, araclar, _ = o.acilis()
        self.assertEqual([a["name"] for a in araclar["result"]["tools"]], ["a"])
        o.gonder({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "b", "arguments": {}}})
        o.bekle(lambda m: m.get("method") == "notifications/tools/list_changed")
        o.bekle(lambda m: m.get("id") == 7)
        self.assertEqual([a["name"] for a in o.istek(8, "tools/list")["result"]["tools"]], ["a", "b"])
        o.kapat()
        o2 = Oturum(self.t, self.ortam)
        _, araclar, _ = o2.acilis()
        self.assertEqual([a["name"] for a in araclar["result"]["tools"]], ["a", "b"])
        o2.kapat()

    def test_yavas_acilista_istek_acilir_cevabi_alir_sonra_calisir(self):
        self.ilk_acilis()
        self.ortam["GECIKME"] = "2"
        eski_sinir = tembel.ACILIS_SINIRI
        tembel.ACILIS_SINIRI = 0.5
        try:
            o = Oturum(self.t, self.ortam)
            o.acilis()
            cevap = o.istek(9, "tools/call", {"name": "a", "arguments": {}})
            self.assertTrue(cevap["result"]["isError"])
            time.sleep(2.5)
            cevap = o.istek(10, "tools/call", {"name": "a", "arguments": {}})
            self.assertEqual(cevap["result"]["content"][0]["text"], "cevap:a")
            o.kapat()
        finally:
            tembel.ACILIS_SINIRI = eski_sinir
        self.assertEqual(self.acilis_sayisi(), 2)

    def test_farkli_istemci_kendi_kaydini_kullanir(self):
        self.ilk_acilis()
        o = Oturum(self.t, self.ortam)
        ini = o.istek(1, "initialize", {**INIT, "clientInfo": {"name": "codex", "version": "1"}})
        self.assertEqual(ini["result"]["serverInfo"]["name"], "sahte")
        self.assertEqual(self.acilis_sayisi(), 2, "kaydı olmayan istemci için gerçek sunucu açılır")
        o.kapat()


class KayitTest(unittest.TestCase):
    def test_tapu_ve_uyap_tembel_baslaticiyla_kaydedilir(self):
        from unittest import mock
        with mock.patch.object(claude_ayari.ortak, "bilesen_var", return_value=True), \
                mock.patch.object(claude_ayari.ortak, "mask_python", return_value=Path("mask/python.exe")), \
                mock.patch.object(claude_ayari.ortak, "uyap_acik", return_value=True), \
                mock.patch.object(Path, "exists", return_value=True):
            g = claude_ayari.istenen_girdiler()
        self.assertEqual(g["arthur-tapu"]["args"][2:], ["sunucu", "--tembel", "tapu", "--ui-ile"])
        self.assertEqual(g["arthur-uyap"]["args"][2:], ["sunucu", "--tembel", "uyap"])
        self.assertEqual(g["arthur-uyap"]["command"], str(Path("mask/python.exe")), "UYAP Mask'in Python'unda kalır")
        self.assertEqual(g["arthurlegal-yerel"]["args"][2:], ["sunucu"])


if __name__ == "__main__":
    unittest.main()
