# MTG Arena AI Coach

MTG Arena `Player.log` dosyalarını ve oyunun yerel kart veritabanını **salt-okunur** olarak inceleyen, Google Gemini AI ile maç analizi, görsel tur sahneleri ve koleksiyon/bütçe duyarlı kart önerileri üreten yerel web ve Windows masaüstü uygulaması.

## Öne Çıkan Özellikler

- **Otomatik `Player.log` Takibi & Çoklu Kurulum Desteği:** Windows kayıt defteri, Steam `libraryfolders.vdf`, Epic Games ve özel disk yollarını otomatik keşfeder (`MTGA_DIR` / Ayarlar üzerinden elle seçim de yapılabilir).
- **Görsel Tur & Savaş Sahneleri:** Ek LLM çağrısı olmadan her kritik karar anı ve tekrarlayan kalıp için saldırı/blok çarpışmalarını, hasar değişimini, hedefli büyü/yetenekleri ve tur sonu elini kart çizimleriyle (`art_crop`) görselleştirir.
- **Gemini AI Koçluk & Araç Destekli Sohbet:**
  - Tekli maç analizi ve takip soruları.
  - Çoklu maç koçluk özeti (canlı SSE ilerleme akışıyla).
  - **Koçluk Sohbeti** ve **Deste Kurma Sohbeti** (kart sorgulama, koleksiyon arama, format yasallığı ve atomik deste taslağı doğrulama araçlarıyla).
- **Deste Ailesi, Sürüm (A/B) Takibi & Grafikler:** Ana deste ve üretilen alt sürümleri (`_AI_0WC`, `_AI_v2_0WC` vb.) gruplar, kazanma/kaybetme grafikleri (`Kazanma %`, `Net Skor`, `Sürüm & Mana`, `Tur Dağılımı`) sunar ve yerel deste arşiviyle Arena'dan silinen desteleri korur.
- **3 Kademeli Kart Önerisi & Meta Karşılaştır:** `0 Wildcard`, `Ekonomik` ve `Tam Hedef / Meta` önerileri üretir, format yasallığını doğrular ve MTGA Import çıktısı verir.
- **Hızlı Kart Görselleri & Metin İçi Popup:** Metinlerdeki kart adlarını otomatik vurgular, üzerine gelince tam kart önizlemesi açar; Scryfall indirmelerini Keep-Alive havuzu, paralel CDN yönlendirmesi, negatif önbellek ve soldan sağa shimmer dalgasıyla hızlandırır.

## Kurulum ve Çalıştırma (Geliştirme)

1. **Python 3.12+** ortamında bağımlılıkları kurun:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
2. İsteğe bağlı olarak `.env.example` dosyasını `.env` olarak kopyalayıp `GEMINI_API_KEY` ekleyebilirsiniz (uygulama içindeki **⚙ Ayarlar & Kurulum** penceresinden girilen anahtar Windows DPAPI ile şifrelenerek saklanır).
3. Uygulamayı başlatın:
   - **Tarayıcı / geliştirme modu:** `python run_app.py` (`http://127.0.0.1:8765`)
   - **Masaüstü penceresi (2-süreçli Edge WebView2):** `python desktop.py`

### MTG Arena Hazırlığı
- Oyunda **Options → Account → Detailed Logs (Plugin Support)** seçeneğini açıp oyunu yeniden başlatın.
- *(Opsiyonel)* Yalnızca oynanan destelerin ötesinde tam koleksiyonla `0 Wildcard` önerisi almak için Overwolf + AetherHub MTGA Assistant kullanılabilir; kurulu olmasa da uygulama tüm çekirdek özellikleriyle çalışır. Farklı klasöre/profile kurulmuş Overwolf kurulumları otomatik taranır veya Ayarlar'dan seçilebilir.

## Windows Masaüstü `.exe` Paketleme

```powershell
pip install -r requirements-build.txt
powershell -ExecutionPolicy Bypass -File build\build_windows.ps1
```

Çıktılar `dist\MTGA_AI_Coach\MTGA_AI_Coach.exe`, `dist\MTGA_AI_Coach_Windows_x64.zip` ve `dist\SHA256SUMS.txt` olarak üretilir.

### Otomatik GitHub Release

Bir sürüm etiketi (`v*`) gönderdiğinizde [release.yml](.github/workflows/release.yml) GitHub Actions iş akışı Windows paketini otomatik derler, SHA-256 doğrulama özetini üretir ve GitHub Releases sayfasında yayınlar:

```powershell
git tag v0.1.0
git push origin v0.1.0
```

## Güvenlik ve Gizlilik

- Oyun dosyaları ve yerel kart veritabanı yalnızca **salt-okunur** açılır; oyun belleğine müdahale edilmez.
- Oyuncu ve rakip ekran adları toplanmaz ve saklanmaz.
- Yerel sunucu yalnızca `127.0.0.1` arayüzünde çalışır; `Host`/`Origin`/`Sec-Fetch-Site`/`X-App-Token` doğrulaması ve sıkı `Content-Security-Policy` başlıklarıyla korunur.
- Gemini API anahtarı Windows üzerinde DPAPI (`CryptProtectData`) ile şifrelenir ve loglardan maskelenir.
