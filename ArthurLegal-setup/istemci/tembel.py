"""Tembel başlatıcı: ArthurTapu ve UYAP sunucularını ilk gerçek çağrıya kadar açmaz.

Claude Desktop ve ChatGPT her oturumda kayıtlı bütün MCP sunucularını açar ve yalnız tanıtımlarını
(initialize, tools/list, prompts/list) ister. Ölçüm (12.12.2026, 30 gün): tapu ve UYAP her biri yaklaşık
160 kez açıldı, sohbetten neredeyse hiç çağrılmadı; UYAP'ın açılışı en kötü 58 sn sürdü.

Bu başlatıcı o tanıtımları son gerçek açılıştan kalan kayıttan (veri/tembel/<ad>.json) anında verir.
Gerçek sunucu (`al.py <ad> ...`) ancak liste dışı bir istek (tools/call gibi) gelince, aynı Python ile
açılır; istek ona aktarılır, cevabı aynen döner. Araç adları, sunucu adı ve UYAP'ın ArthurMask Python'unda
çalışması değişmez. Kayıt yoksa ya da sunucu dosyaları değiştiyse ilk açılış eskisi gibi hemen yapılır.
Gerçek sunucunun listesi kayıttan farklı çıkarsa kayıt yenilenir ve istemciye `list_changed` bildirilir.

Yalnız standart kütüphane; Python 3.8+ (UYAP, ArthurMask'in Python'unda çalışır). Günlüğe içerik yazılmaz.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

SURUM_DIZINI = Path(__file__).resolve().parents[1]
KOK = Path(os.environ.get("ARTHURLEGAL_KOK") or SURUM_DIZINI.parents[1])
AL = KOK / "bin" / "al.py"
ONBELLEK = KOK / "veri" / "tembel"
# Gerçek sunucu bu kadar saniyede açılmazsa bekleyen istek "açılıyor" cevabı alır; açılış arka planda sürer.
# İstemcilerin istek süresi 60 sn (Claude Desktop), bu yüzden altında kalır.
ACILIS_SINIRI = float(os.environ.get("AL_TEMBEL_SINIR") or 45)
LISTE_BILDIRIMI = {
    "tools/list": "notifications/tools/list_changed",
    "prompts/list": "notifications/prompts/list_changed",
    "resources/list": "notifications/resources/list_changed",
    "resources/templates/list": "notifications/resources/list_changed",
}


def _metin(tr: str, en: str, az: str) -> str:
    try:
        import ortak
        return ortak.metin(tr, en, az)
    except Exception:  # noqa: BLE001: dil ayarı okunamazsa Türkçe
        return tr


def anahtar(ad: str, args: list) -> str:
    """Kaydın geçerlilik anahtarı: sürüm klasörü, argümanlar, Python ve sunucu dosyalarının boyut ve tarihi."""
    h = hashlib.sha256(json.dumps([ad, args, sys.version, str(SURUM_DIZINI)], ensure_ascii=False).encode())
    dizin = SURUM_DIZINI / ad
    if dizin.is_dir():
        for p in sorted(dizin.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            try:
                s = p.stat()
            except OSError:
                continue
            h.update(f"{p.relative_to(dizin).as_posix()}|{s.st_size}|{s.st_mtime_ns}".encode())
    return h.hexdigest()


class Tembel:
    def __init__(self, ad: str, args: list, komut: list | None = None,
                 giris=None, cikis=None, onbellek_dizini: Path | None = None):
        self.ad, self.args = ad, list(args)
        self.komut = komut or [sys.executable, "-B", str(AL), ad, *self.args]
        self.giris = giris or sys.stdin.buffer
        self.cikis = cikis or sys.stdout.buffer
        self.dosya = (onbellek_dizini or ONBELLEK) / f"{ad}.json"
        self.anahtar = anahtar(ad, self.args)
        self.yaz_kilit = threading.Lock()
        self.kilit = threading.RLock()
        self.cocuk = None
        self.hazir = threading.Event()
        self.basliyor = False
        self.init_params = None
        self.istemci = ""            # kaydın istemci anahtarı: protokol sürümü ve istemci adı
        self.bekleyen = []           # gerçek sunucu açılırken gelen mesajlar
        self.cevaplandi = set()      # süre dolunca başlatıcının kendisi cevapladığı istek kimlikleri
        self.ucusta = {}             # gerçek sunucuya aktarılan, cevabı beklenen istekler: kimlik -> yöntem
        self.ic = {}                 # başlatıcının kendi istekleri: kimlik -> [olay, cevap]
        self.ic_sayac = 0
        self.kayit = self._oku()

    # ------------------------------------------------------------------ kayıt
    def _oku(self) -> dict:
        try:
            veri = json.loads(self.dosya.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return veri if isinstance(veri, dict) and veri.get("anahtar") == self.anahtar else {}

    def _kaydet(self) -> None:
        try:
            self.dosya.parent.mkdir(parents=True, exist_ok=True)
            gecici = self.dosya.with_name(f"{self.dosya.name}.{os.getpid()}.tmp")
            gecici.write_text(json.dumps(self.kayit, ensure_ascii=False), encoding="utf-8")
            os.replace(gecici, self.dosya)
        except OSError:
            pass

    def _istemci_kaydi(self) -> dict:
        return self.kayit.get("istemciler", {}).get(self.istemci) or {}

    def _istemci_kaydini_yaz(self, alan: str, deger) -> None:
        with self.kilit:
            self.kayit["anahtar"] = self.anahtar
            ist = self.kayit.setdefault("istemciler", {}).setdefault(self.istemci, {})
            ist[alan] = deger
            self._kaydet()

    # ------------------------------------------------------------------ yazma
    def _yaz(self, mesaj) -> None:
        veri = mesaj if isinstance(mesaj, bytes) else json.dumps(mesaj, ensure_ascii=False).encode("utf-8")
        with self.yaz_kilit:
            self.cikis.write(veri.rstrip(b"\r\n") + b"\n")
            self.cikis.flush()

    def _cevap(self, kimlik, sonuc=None, hata=None) -> None:
        m = {"jsonrpc": "2.0", "id": kimlik}
        m.update({"error": hata} if hata is not None else {"result": sonuc})
        self._yaz(m)

    def _cocuga(self, mesaj) -> bool:
        c = self.cocuk
        if c is None or c.stdin is None:
            return False
        try:
            c.stdin.write(json.dumps(mesaj, ensure_ascii=False).encode("utf-8") + b"\n")
            c.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    # ------------------------------------------------------------------ gerçek sunucu
    def _ic_istek(self, yontem: str, params=None, sure: float | None = None):
        with self.kilit:
            self.ic_sayac += 1
            kimlik = f"tembel-{self.ic_sayac}"
            kutu = [threading.Event(), None]
            self.ic[kimlik] = kutu
        mesaj = {"jsonrpc": "2.0", "id": kimlik, "method": yontem}
        if params is not None:
            mesaj["params"] = params
        if not self._cocuga(mesaj):
            return None
        kutu[0].wait(sure)
        with self.kilit:
            self.ic.pop(kimlik, None)
        return kutu[1]

    def _okuyucu(self, cocuk) -> None:
        for satir in iter(cocuk.stdout.readline, b""):
            if not satir.strip():
                continue
            try:
                m = json.loads(satir)
            except ValueError:
                continue
            kimlik = m.get("id") if isinstance(m, dict) else None
            if "method" not in m and kimlik in self.ic:
                kutu = self.ic[kimlik]
                kutu[1] = m
                kutu[0].set()
                continue
            if "method" not in m and kimlik is not None:
                with self.kilit:
                    yontem = self.ucusta.pop(kimlik, None)
                    atla = kimlik in self.cevaplandi
                    self.cevaplandi.discard(kimlik)
                if atla:
                    continue
                if yontem in LISTE_BILDIRIMI and "result" in m and not m["result"].get("nextCursor"):
                    self._liste_kaydet(yontem, m["result"])
            self._yaz(satir)
        try:
            cocuk.stdout.close()
            cocuk.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        self._kapandi(cocuk)

    def _kapandi(self, cocuk) -> None:
        with self.kilit:
            if self.cocuk is not cocuk:
                return
            self.cocuk, self.basliyor = None, False
            self.hazir.clear()
            kalan = list(self.ucusta.items())
            self.ucusta.clear()
            for kutu in self.ic.values():
                kutu[0].set()
        mesaj = _metin(f"{self.ad} sunucusu kapandı; isteği bir kez daha deneyin.",
                       f"The {self.ad} server stopped; please try the request once more.",
                       f"{self.ad} serveri bağlandı; sorğunu bir dəfə də təkrarlayın.")
        for kimlik, yontem in kalan:
            self._hata_cevabi(kimlik, yontem, mesaj)

    def _hata_cevabi(self, kimlik, yontem, mesaj) -> None:
        if yontem == "tools/call":
            self._cevap(kimlik, {"content": [{"type": "text", "text": mesaj}], "isError": True})
        else:
            self._cevap(kimlik, hata={"code": -32603, "message": mesaj})

    def _liste_kaydet(self, yontem: str, sonuc) -> bool:
        listeler = dict(self._istemci_kaydi().get("listeler") or {})
        eski = listeler.get(yontem)
        if eski == {"result": sonuc}:
            return False
        listeler[yontem] = {"result": sonuc}
        self._istemci_kaydini_yaz("listeler", listeler)
        return eski is not None

    def baslat(self, bekle: bool = False):
        """Gerçek sunucuyu açar ve el sıkışmayı başlatıcı yapar. bekle=True: initialize sonucunu döndürür."""
        with self.kilit:
            if self.cocuk is not None:
                if bekle:
                    self.hazir.wait()
                return self._istemci_kaydi().get("initialize")
            try:
                self.cocuk = subprocess.Popen(self.komut, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                              stderr=None, env=os.environ.copy())
            except OSError:
                kuyruk, self.bekleyen = self.bekleyen, []
                for m in kuyruk:
                    if m.get("id") is not None:
                        self._hata_cevabi(m["id"], m.get("method"), _metin(
                            f"{self.ad} sunucusu açılamadı.", f"The {self.ad} server could not start.",
                            f"{self.ad} serveri açıla bilmədi."))
                return None
            self.basliyor = True
            cocuk = self.cocuk
        threading.Thread(target=self._okuyucu, args=(cocuk,), daemon=True).start()
        sonuc = {}
        if bekle:
            self._el_sikis(cocuk, sonuc)
            return sonuc.get("initialize")
        threading.Thread(target=self._el_sikis, args=(cocuk, sonuc), daemon=True).start()
        return None

    def _el_sikis(self, cocuk, sonuc: dict) -> None:
        params = self.init_params or {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "arthur-tembel", "version": "1"}}
        cevap = self._ic_istek("initialize", params)
        if self.cocuk is not cocuk or not cevap or "result" not in cevap:
            return
        sonuc["initialize"] = cevap["result"]
        self._istemci_kaydini_yaz("initialize", cevap["result"])
        self._cocuga({"jsonrpc": "2.0", "method": "notifications/initialized"})
        # Kayıttaki listeler gerçek sunucununkiyle karşılaştırılır; fark varsa kayıt yenilenir, istemciye bildirilir.
        for yontem in list((self._istemci_kaydi().get("listeler") or {}).keys()):
            yeni = self._ic_istek(yontem, {}, ACILIS_SINIRI)
            if yeni and "result" in yeni and not yeni["result"].get("nextCursor") and self._liste_kaydet(yontem, yeni["result"]):
                self._yaz({"jsonrpc": "2.0", "method": LISTE_BILDIRIMI[yontem]})
        with self.kilit:
            if self.cocuk is not cocuk:
                return
            self.basliyor = False
            self.hazir.set()
            kuyruk, self.bekleyen = self.bekleyen, []
        for m in kuyruk:
            self._aktar(m)

    def _aktar(self, m: dict) -> None:
        kimlik = m.get("id")
        with self.kilit:
            if kimlik is not None and kimlik in self.cevaplandi:
                return
            if kimlik is not None and "method" in m:
                self.ucusta[kimlik] = m["method"]
        if not self._cocuga(m) and kimlik is not None and "method" in m:
            with self.kilit:
                self.ucusta.pop(kimlik, None)
            self._hata_cevabi(kimlik, m["method"], _metin(
                f"{self.ad} sunucusu açılamadı.", f"The {self.ad} server could not start.",
                f"{self.ad} serveri açıla bilmədi."))

    def _sure_doldu(self, m: dict) -> None:
        kimlik = m["id"]
        with self.kilit:
            if self.hazir.is_set() or m not in self.bekleyen:
                return
            self.bekleyen.remove(m)
            self.cevaplandi.add(kimlik)
        self._hata_cevabi(kimlik, m.get("method"), _metin(
            f"{self.ad} sunucusu açılıyor; birkaç saniye sonra isteği bir kez daha deneyin.",
            f"The {self.ad} server is starting; please retry the request in a few seconds.",
            f"{self.ad} serveri açılır; bir neçə saniyədən sonra sorğunu bir dəfə də təkrarlayın."))

    # ------------------------------------------------------------------ istemci mesajları
    def isle(self, m: dict) -> None:
        yontem, kimlik = m.get("method"), m.get("id")
        istek = yontem is not None and kimlik is not None
        if yontem is None:  # istemcinin bir cevabı (örneğin sunucunun sorduğu bir şeye): gerçek sunucuya
            if self.hazir.is_set():
                self._aktar(m)
            return
        if yontem == "initialize" and istek:
            self.init_params = m.get("params") or {}
            istemci = self.init_params.get("clientInfo") or {}
            self.istemci = f"{self.init_params.get('protocolVersion', '')}|{istemci.get('name', '')}"
            kayitli = self._istemci_kaydi().get("initialize")
            if kayitli:
                self._cevap(kimlik, kayitli)
                return
            sonuc = self.baslat(bekle=True)
            if sonuc is None:
                self._cevap(kimlik, hata={"code": -32603, "message": f"{self.ad} sunucusu açılamadı."})
            else:
                self._cevap(kimlik, sonuc)
            return
        if yontem == "notifications/initialized":  # gerçek sunucuya başlatıcı kendi el sıkışmasında gönderir
            return
        if self.hazir.is_set():
            self._aktar(m)
            return
        if istek and yontem == "ping":
            self._cevap(kimlik, {})
            return
        kayit = (self._istemci_kaydi().get("listeler") or {}).get(yontem)
        if istek and kayit and not (m.get("params") or {}).get("cursor"):
            self._cevap(kimlik, kayit.get("result"))
            return
        with self.kilit:
            if self.hazir.is_set():
                hemen = True
            else:
                hemen = False
                self.bekleyen.append(m)
                baslat = self.cocuk is None
        if hemen:
            self._aktar(m)
            return
        if baslat:
            self.baslat()
        if istek:
            t = threading.Timer(ACILIS_SINIRI, self._sure_doldu, args=(m,))
            t.daemon = True
            t.start()

    def calistir(self) -> int:
        for satir in iter(self.giris.readline, b""):
            if not satir.strip():
                continue
            try:
                m = json.loads(satir)
            except ValueError:
                continue
            if isinstance(m, dict):
                self.isle(m)
        c = self.cocuk
        if c is not None:
            try:
                c.stdin.close()
                c.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                c.kill()
        return 0


def main(argv: list) -> int:
    if not argv:
        sys.stderr.write("kullanım: al.py sunucu --tembel <tapu|uyap> [argümanlar]\n")
        return 2
    return Tembel(argv[0], argv[1:]).calistir()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
