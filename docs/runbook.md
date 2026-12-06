# Runbook — Faz 1 sinyal botu (TradingView → webhook → Telegram)

Bot **emir göndermez**: TradingView alert'lerini doğrular, boyut önerisi ekler ve tek bir Telegram sohbetine iletir.
Tasarım kararları: `docs/adr/0000`, `docs/adr/0004`. Spesifikasyon: `docs/SPEC.md` §5.

İçindekiler: 1 Ön koşullar · 2 Kurulum · 3 Sırlar ve config · 4 Servis · 5 Seçenek A (DuckDNS + Caddy) ·
6 Seçenek B (kendi bilgisayarın + tünel) · 7 İstemci IP doğrulaması · 8 TradingView alarmları · 9 Duman testi ·
10 Günlük işletim · 11 Sorun giderme · 12 Kabul testi (SPEC §5.7) · 13 Yerel web paneli (Faz 2) · 14 Faz 2 araçları

> **Doğrulama durumu.** Caddy, Tailscale ve Cloudflare ile ilgili maddeler 2026-11-13'te projelerin resmi GitHub
> depolarından (doküman kaynağı ve kaynak kod), `ufw` ve `chronyc` sözdizimi Ubuntu man sayfalarından okundu.
> **(VERIFY)** ile işaretli maddeler bu oturumdan erişilemeyen resmi sayfalara dayanır; uygulamadan önce o sayfadan
> kontrol et. TradingView'ın webhook kuralları (4 kaynak IP, yalnızca 80/443, 3 sn, mTLS yok) senin verdiğin
> değerlerdir ve `config/tv_alerts.yaml`'da durur; **her kurulumda** TradingView'ın "About webhooks" sayfasıyla karşılaştır.

## 1. Ön koşullar

- Ubuntu 22.04 ya da üstü, `git`, `curl`.
- TradingView hesabında webhook (ücretli plan) ve 2FA açık.
- **Grafikteki sembol için gerçek zamanlı veri (VERIFY: TradingView hesabından doğrula).** Bilindiği kadarıyla CME
  vadelileri (`CME_MINI:MES1!`) ek veri aboneliği olmadan gecikmeli gelir ve alarmlar gecikmeli barlarda tetiklenir. O
  durumda her giriş "[BAYAT SİNYAL — ATLA]" olur, o işlemin stop/çıkış mesajları hiç gelmez, heartbeat ise gelmeye
  devam eder: bot sağlıklı görünür ama kullanılabilir tek sinyal iletmez. Gerçek zamanlı veri yoksa abonelik al ya
  da stratejileri gerçek zamanlı gelen bir sembolde çalıştır. Sembolün puanı `US500.cash` ile aynı ölçekte olmalı
  **ve** venue profilindeki `signal.tv_symbols` listesinde yazmalı (3.3); listede olmayan sembolün girişleri
  "[SİNYAL — ATLA] Sembol kabul listesinde değil" olarak gelir.
- Bir Telegram hesabı.
- İki dağıtım yolundan biri (ikisi de ücretsiz):
  - **Seçenek A:** internetten 80 ve 443 portlarına ulaşılabilen bir Ubuntu makine (ücretsiz katmanlı bir VPS ya da evdeki
    makine + modemde port yönlendirme) + ücretsiz DuckDNS alt alan adı + Caddy.
  - **Seçenek B:** kendi Ubuntu bilgisayarın, port açmadan: Tailscale Funnel (önerilen) ya da Cloudflare hızlı tünel
    (yalnızca deneme için).

| | A: DuckDNS + Caddy | B1: Tailscale Funnel | B2: Cloudflare hızlı tünel |
|---|---|---|---|
| Adres | `https://ALT-ALAN.duckdns.org` (kalıcı) | `https://MAKINE.TAILNET.ts.net` (kalıcı) | `https://RASTGELE.trycloudflare.com` (her başlatmada değişir) |
| Açık port | 80 (herkese), 443 (yalnızca TradingView) | yok | yok |
| IP süzme | ufw + Caddy + bot | yalnızca bot | yalnızca bot |
| Aynı anda iki yol | — | Funnel ve Cloudflare tüneli birlikte açık kalmasın; kullanmadığını kapat (`tailscale funnel reset`) | aynı |
| 10 günlük kabul testi için | uygun | uygun (bilgisayar hep açık olmalı) | **uygun değil** (adres değişince alarmlar boşa gider) |

## 2. Kurulum

Aşağıda depo `/opt/propbot` altında ve servis **kendi (root olmayan) kullanıcınla** çalışır varsayılır. Seçenek B'de
depo `~/Belgeler/propbot` gibi bir yerde kalabilir; o zaman `deploy/propbot.service` içindeki yolları ona göre yaz.

```bash
sudo install -d -o "$USER" -g "$USER" /opt/propbot
git clone https://github.com/Nogeday/propbot.git /opt/propbot
cd /opt/propbot
curl -LsSf https://astral.sh/uv/install.sh | sh                # uv yoksa (ya da: pipx install uv); sonra yeni terminal aç
uv sync --frozen --no-dev                                      # .venv/ oluşur; sürümler uv.lock'tan
mkdir -p data && chmod 700 data
uv run propbot config check
```

Saat eşitlemesi (tazelik kontrolü ve gecikme ölçümü sunucu saatine dayanır):

```bash
sudo apt install chrony
chronyc tracking        # "System time : 0.000… seconds slow/fast of NTP time" → fark 1 saniyenin çok altında olmalı
```

## 3. Sırlar ve config

### 3.1 Telegram botu
1. Telegram'da `@BotFather` → `/newbot` → bot adını ver → **token**'ı al.
2. Kendi botuna bir mesaj yaz (ör. `merhaba`); bot sana özel sohbette ulaşabilsin.
3. Sohbet kimliğini öğren (token kabuk geçmişine yazılmasın diye `read -rs` ile):
   ```bash
   read -rs TG && curl -s "https://api.telegram.org/bot${TG}/getUpdates" | python3 -m json.tool | grep -A3 '"chat"'; unset TG
   ```
   `"id": 123456789` satırındaki **pozitif** sayı senin sohbet kimliğin. Negatif sayı grup/kanal demektir; bot onları
   reddeder (değişmez kural 7: tek kişisel sohbet).

### 3.2 `.env`
```bash
cp .env.example .env && chmod 600 .env
python3 -c "import secrets; print(secrets.token_urlsafe(32))"      # TV_WEBHOOK_TOKEN için
nano .env
```

| Anahtar | Değer |
|---|---|
| `TELEGRAM_BOT_TOKEN` | BotFather'ın verdiği token |
| `TELEGRAM_ALLOWED_CHAT_ID` | 3.1'deki pozitif sayı |
| `TV_WEBHOOK_TOKEN` | üretilen rastgele değer (en az 32 karakter; harf, rakam, `-`, `_`). Aynısı Pine girdisine yazılır |
| `PROPBOT_PIN` | 6–12 haneli sayı (`/kill` ve `/devam` onayı) |

`.env` yalnızca sahibi tarafından okunabilir olmalı (`chmod 600`); değilse bot başlamaz. Dosya git'e girmez.
Broker ya da prop firması şifresi **hiçbir yere** yazılmaz (değişmez kural 6).

### 3.3 `config/`
- `config/tv_alerts.yaml` → `webhook.source_ips`: TradingView'ın resmi sayfasındaki dört adresle aynı mı? Değiştiyse
  dosyayı, Caddyfile'ı ve ufw kurallarını **birlikte** güncelle; `rules_verified_at` tarihini yaz.
- `config/tv_alerts.yaml` → `alerts`: kurduğun her TradingView alarmı için bir satır ve bitiş tarihi (8. bölüm).
- `config/venues/ftmo_2step_100k.yaml` → `contract.*`: MT5'te Piyasa Gözlemi → `US500.cash` üzerinde sağ tık →
  **Özellikler (Specification)** penceresinden oku ve yaz:

  | Profil alanı | MT5 penceresindeki satır |
  |---|---|
  | `tick_size` | Tick size (tick boyutu) |
  | `tick_value_per_lot` | Tick value (tick değeri, hesap para biriminde, 1 lot için) |
  | `min_lot` | Minimal volume (en küçük hacim) |
  | `lot_step` | Volume step (hacim adımı) |

  Bu alanlar boşken bot çalışır; mesajda lot yerine "boyut hesaplanamadı, risk ≈ $250" yazar.
- `config/venues/ftmo_2step_100k.yaml` → `signal` (firmanın kuralı değil, botun kendi giriş süzgeci; ADR-0006):
  - `tv_symbols`: girişine izin verilen TradingView sembolleri. Buraya yalnızca **puan ölçeği `US500.cash` ile aynı**
    olan grafikleri yaz (S&P 500 endeksi 5000 civarındayken 1 puan = 1 endeks puanı). Bot stop/TP **mesafesini**
    olduğu gibi `US500.cash`'e uygulatır; başka ölçekteki bir grafiğin (ör. `CME_MINI:NQ1!`, bir hisse, `SPY`)
    mesafesi anlamsız bir işlem olurdu. Karşılaştırma **birebirdir**: alert'in gönderdiği yazım (`syminfo.tickerid`,
    çoğunlukla `BORSA:SEMBOL`) listede harfi harfine olmalı. Bir sembolü ilk kez kullanmadan önce: (1) TradingView'da
    o sembolün fiyatını MT5'teki `US500.cash` fiyatıyla karşılaştır (aradaki fark birkaç puanı geçmemeli; vadeli
    sözleşmede baz farkı olağandır), (2) duman testinden sonra ilk gerçek alert'te mesaj başlığındaki sembolün listedekiyle
    aynı yazıldığına bak. Yazım tutmazsa bot "[SİNYAL — ATLA] Sembol kabul listesinde değil (…)" der ve parantez içinde
    TradingView'ın gönderdiği yazımı gösterir: o yazımı listeye ekle, `uv run propbot config check`, servisi yeniden başlat.
  - `min_stop_points` (1.5): giriş ile stop arası bundan darsa giriş "[SİNYAL — ATLA] Stop çok dar" olur. Çok dar stop
    çok büyük lot ister; spread ve kayma tek başına stop'a götürebilir. Değeri değiştirmek bir risk kararıdır: gerekçesini
    `docs/adr/` altına yaz.
- Her değişiklikten sonra: `uv run propbot config check` (çıktıdaki "Sinyal süzgeci" satırı listeyi ve eşiği gösterir).

## 4. Servis (systemd)

```bash
sudo cp deploy/propbot.service /etc/systemd/system/propbot.service
sudo nano /etc/systemd/system/propbot.service      # User=<kullanıcın>; WorkingDirectory / ExecStart / ReadWritePaths yolları
sudo systemctl daemon-reload
sudo systemctl enable --now propbot
systemctl status propbot
journalctl -u propbot -f                           # JSON satırları; sırlar *** olarak maskelenir
curl -s http://127.0.0.1:8000/healthz              # {"status":"ok"}
```

- Bot yalnızca `127.0.0.1:8000`'i dinler; dışarıya TLS vekili (Caddy) ya da tünel açar.
- **Bir veritabanında tek `propbot serve` çalışır** (`data/propbot.db.lock` kilidi). Servis çalışırken elle ikinci bir
  kopya başlatırsan kopya hiçbir şeye dokunmadan `HATA: …` ile çıkar; port doluysa da öyle.
- **Bir Telegram botuyla da tek kopya çalışır.** İki kopya aynı botu dinlerse Telegram her komutu yalnızca birine verir:
  `/kill <PIN>` deneme kopyasına düşerse "KILL etkin" yanıtını görürsün, canlı servis ise sinyal göndermeye devam eder.
  Bot bunu iki katmanda engeller (kullanıcı kararı 53):
  - **Aynı makinede:** ayrı `--db` ve `--port` verilmiş olsa bile ikinci kopya `HATA: bu Telegram botuyla çalışan
    başka bir propbot serve var` ile, hiçbir şeye dokunmadan çıkar (bot kimliğine bağlı, makine genelinde kilit).
  - **Başka makinede / konteynerde** (kilit oraya ulaşmaz): yeni gelen kopya, Telegram'a ulaştıktan sonraki bir dakika
    içinde iki kez "başka biri de dinliyor" (409 Conflict) yanıtı alırsa **beklemeye** geçer ve "[ALARM] Bu PropBot
    kopyası (makine adı) BEKLEMEDE" mesajını gönderir. Beklemedeki kopya çalışmaya devam eder ama komut almaz ve
    **giriş sinyali iletmez**; açık işlemlerin stop/çıkış/iptal mesajlarını iletir. Zaten çalışan kopya botu tutar ve
    "Aynı bot token'ıyla başka bir süreç güncelleme çekiyor" alarmını verir. İstisna: öbür dinleyici yol vermiyorsa
    (PropBot olmayan bir program aynı token'ı kullanıyor, ya da bot başka yerde webhook'a bağlanmış) zaten çalışan
    kopya da iki dakika boyunca "başka biri dinliyor" yanıtından başka yanıt alamayınca beklemeye geçer: komutlarının
    kendisine ulaşacağından emin olamayan kopya giriş iletmez. O durumda öbür programı durdur ya da token'ı yenile.
  - **Beklemeden çıkış:** hangi kopya çalışmalıysa öbürünü durdur, sonra beklemedeki kopyayı yeniden başlat
    (`sudo systemctl restart propbot`). Kopya yaklaşık bir dakika tek başına kalınca (sessiz bir botta 70 saniye kadar)
    "[BİLGİ] … yeniden ETKİN" bildirimini gönderir; o bildirim gelene kadar giriş sinyalleri "[SİNYAL — ATLA] … Bu kopya
    beklemeden çıkıyor" olarak gelir. **O bir dakikada kopyayı yeniden başlatma:** her yeniden başlatma süreyi baştan
    başlatır ve arada gelen alert'ler kaybolur. ETKİN yerine "… yeniden başlatıldı, ama … yine BEKLEMEDE" alarmı gelirse öbür kopya hâlâ dinliyordur (bu alarm 5 dakikada
    en çok bir kez gelir; ondan sonraki bir denemede ETKİN gelmediyse kopya yine beklemededir).
    Bekleme kendiliğinden bitmez (kopya, öbürünü rahatsız etmemek için yeniden dinlemeyi denemez).
  - Yeni kopyanın başladığı ilk saniyelerde gönderdiğin bir komut ona gitmiş olabilir. Bot bunu şöyle karşılar: varıştan
    sonraki ilk 3 saniyede gelen komutları bekletir; kopya beklemeye geçerse `/kill` ve `/duraklat` o kopyada yine
    uygulanır ve yanıtın sonunda "[BEKLEMEDE] … öbür sürece ULAŞMADI. Yeniden gönder." yazar, öbür komutlar "Bu kopya
    BEKLEMEDE … komutun UYGULANMADI. Yeniden gönder" yanıtını alır. Bu yanıtlardan birini görürsen komutu yeniden gönder.
  - Bir şey denemek için **önce servisi durdur** (`sudo systemctl stop propbot`); yan yana deneme kopyası gerekiyorsa
    ona BotFather'dan ayrı bir bot ve ayrı bir `--env-file` ver. Canlı servisi yeniden başlatırken başka bir makinede
    aynı token'la kopya **dinliyorsa** beklemeye geçen canlı servis olur (yeni gelen odur): önce öbür kopyayı kapat.
    İki kopya aynı dakikada başlarsa ikisi de beklemeye geçer; birini kapatıp öbürünü yeniden başlat.
- Arka plan görevlerinden biri ölürse süreç hata koduyla çıkar, systemd 5 sn sonra yeniden başlatır. Kuyruk ve Telegram
  kutusu `data/propbot.db`'de durur; kaldığı yerden devam eder. Süresi geçmiş giriş sinyalleri "BAYAT" ya da
  "İLETİLEMEDİ" olarak bildirilir, hiçbir zaman geçerli sinyal gibi iletilmez.
- Günlükler journald'dedir; boyut sınırı için `/etc/systemd/journald.conf` → `SystemMaxUse=200M`.
- **`User=` satırına `uv sync` çalıştıran kullanıcıyı yaz.** `.python-version` tam sürümü sabitler (3.12.16). Sistemde
  tam o sürüm yoksa (Ubuntu 22.04'te hiç 3.12 yoktur; sistemin 3.12'si başka bir yamaysa o da sayılmaz) uv yorumlayıcıyı
  o kullanıcının ev dizinine (`~/.local/share/uv/python`) kurar; `readlink -f .venv/bin/python` nereyi gösteriyorsa servis
  kullanıcısı orayı okuyabilmelidir. Aynı nedenle birim dosyasındaki `ProtectHome=true` satırını yalnızca yorumlayıcı da
  depo da `/home` dışında ise aç.
- **Yeniden başlatmayı izlenen pencerelerin dışında yap** (varsayılan pencere: Pzt–Cum 03:00–16:00 New York):
  süreç kapalıyken gelen alert kaybolur.

## 5. Seçenek A — DuckDNS + Caddy + ufw

1. **DuckDNS:** duckdns.org'da oturum aç, bir alt alan adı oluştur (`ALT-ALAN`), sayfadaki **token**'ı not et.
   Makinenin IP'si sabit değilse (ev bağlantısı) güncelleyiciyi kur:
   ```bash
   sudo install -m 600 /dev/null /etc/duckdns.env
   sudo nano /etc/duckdns.env                       # içine tek satır: DUCK_URL="https://www.duckdns.org/update?domains=ALT-ALAN&token=DUCKDNS-TOKEN&ip="
   echo '*/5 * * * * root . /etc/duckdns.env && curl -fsS "$DUCK_URL" >/dev/null' | sudo tee /etc/cron.d/duckdns
   ```
   (`ip=` boş bırakılınca DuckDNS isteğin geldiği adresi kullanır. Yanıt `OK` olmalı.) Ev bağlantısında modemden 80 ve
   443'ü bu makineye yönlendir.
2. **Güvenlik duvarı** (SSH'yi kilitlemeden önce anahtarla girebildiğini doğrula):
   ```bash
   sudo ufw default deny incoming
   sudo ufw default allow outgoing
   sudo ufw limit 22/tcp comment 'SSH'
   sudo ufw allow 80/tcp comment 'ACME HTTP challenge + redirect'
   for ip in 52.89.214.238 34.212.75.30 54.218.53.128 52.32.178.7; do
     sudo ufw allow proto tcp from "$ip" to any port 443 comment 'TradingView webhook'
   done
   sudo ufw enable && sudo ufw status verbose
   ```
   443 yalnızca TradingView'a açıktır. Sertifika bu yüzden HTTP challenge ile (port 80) alınır; 80'i kapatırsan sertifika
   yenilenemez. 80'i de kapatmak istersen DNS challenge gerekir: `caddy-dns/duckdns` eklentili özel bir Caddy derlemesi
   (`xcaddy`) ve Caddyfile'da `tls { dns duckdns {env.DUCKDNS_API_TOKEN} }`.
3. **Caddy:**
   ```bash
   sudo apt install --yes debian-keyring debian-archive-keyring apt-transport-https curl
   curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
   curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
   sudo apt update && sudo apt install caddy
   sudo cp deploy/Caddyfile /etc/caddy/Caddyfile
   sudo nano /etc/caddy/Caddyfile                   # ALT-ALAN-ADIN.duckdns.org → kendi adın
   sudo systemctl reload caddy && journalctl -u caddy -n 30
   ```
   Caddy yalnızca TradingView adreslerinden gelen `POST /tv/webhook` isteğini bota geçirir, gerisini yanıtsız kapatır.
   İstemcinin gönderdiği `X-Forwarded-For` başlığını yok sayar ve gerçek bağlantı adresini yazar.
4. `config/tv_alerts.yaml` → `receiver` varsayılanları bu kurulum içindir (`trusted_proxies: 127.0.0.1, ::1`,
   `client_ip_header: X-Forwarded-For`). Webhook adresin: `https://ALT-ALAN.duckdns.org/tv/webhook`.

## 6. Seçenek B — kendi bilgisayarın, port açmadan

Bilgisayar izlenen pencereler boyunca açık ve uyanık kalmalı (uyku/askıya alma kapalı).

### 6.1 Tailscale Funnel (önerilen)
```bash
curl -fsSL https://tailscale.com/install.sh | sh        # (VERIFY: kurulum komutu için tailscale.com/download)
sudo tailscale up                                        # tarayıcıda oturum aç
sudo tailscale funnel --bg 8000                          # ilk seferde HTTPS ve Funnel'ı açman için bir bağlantı verir
tailscale funnel status                                  # https://MAKINE.TAILNET.ts.net → http://127.0.0.1:8000
```
- Adres kalıcıdır ve 443'ten yayınlanır; `--bg` yapılandırmayı yeniden başlatmalardan sonra da korur. Kapatmak için:
  `sudo tailscale funnel reset`.
- Tailscale, yerel bota ilettiği istekte `X-Forwarded-For` başlığını **kendisi** yazar (istemcinin gönderdiğinin üzerine)
  ve Funnel isteklerine `Tailscale-Funnel-Request: ?1` ekler (kaynak: `tailscale/tailscale` → `ipn/ipnlocal/serve.go`).
  `config/tv_alerts.yaml` → `receiver` varsayılanları değişmeden çalışır.
- Webhook adresin: `https://MAKINE.TAILNET.ts.net/tv/webhook`.

### 6.2 Cloudflare hızlı tünel (yalnızca deneme)
```bash
cloudflared tunnel --url http://localhost:8000           # (VERIFY: cloudflared kurulumu için Cloudflare'in indirme sayfası)
```
- Çıktıdaki `https://RASTGELE.trycloudflare.com` adresi **her başlatmada değişir**; TradingView alarmlarındaki webhook
  adresini her seferinde yeniden yazman gerekir. Hızlı tüneller deneme amaçlıdır, çalışma süresi garantisi yoktur
  (VERIFY: Cloudflare "Quick Tunnels" sayfası). Kalıcı adres, Cloudflare'e eklenmiş bir alan adı ister (ücretsiz değil).
- Cloudflare, bağlanan gerçek istemci adresini `X-Forwarded-For` başlığının **sonuna** ekler (ayrıca
  `CF-Connecting-IP` olarak da verir). Bot her zaman `X-Forwarded-For`'un en sağdaki adresine bakar; config'te
  değişiklik gerekmez. Başka bir başlık adı yazılamaz: desteklenen her vekil yalnızca bu başlığı kendisi yazar,
  diğerleri bir tünelden olduğu gibi geçip taklit edilebilir.
- Webhook adresin: `https://RASTGELE.trycloudflare.com/tv/webhook`.

## 7. İstemci IP doğrulaması nasıl çalışır

Bot her istekte şunu yapar (`propbot/signals/receiver.py`):

1. TCP bağlantısının karşı ucu `receiver.trusted_proxies` içindeyse (varsayılan: yalnızca `127.0.0.1` ve `::1`),
   `X-Forwarded-For` başlığı **zorunludur** ve virgülle ayrılmış listenin **en sağdaki** adresi istemcidir.
   Başlık yoksa ya da bozuksa istek reddedilir (403).
2. Karşı uç güvenilir vekil değilse başlık yok sayılır; istemci, bağlantının kendisidir.
3. İstemci adresi `webhook.source_ips` listesinde değilse 403.

Bu yüzden:
- Bot yalnızca `127.0.0.1`'i dinler; başlığı ancak aynı makinedeki vekil/tünel yazabilir. `--host` ile dış arayüze
  bağlanmak reddedilir.
- `trusted_proxies` listesini genişletme. Geniş bir aralık, başlığı herkesin uydurabilmesi demektir; config yükleyicisi
  256 adresten büyük ya da genel (public) aralıkları kabul etmez.
- uvicorn'un kendi `X-Forwarded-For` işlemesi kapalıdır (`proxy_headers=False`); adresi yalnızca botun kodu yorumlar.
- Seçenek B'de adresini bilen herkes tünelden bota ulaşabilir; koruma botun IP süzgeci + token'dır. IP süzgeci
  "TradingView'dan geldi"yi, token "benim alarmımdan geldi"yi kanıtlar; token'ı kimseyle paylaşma.
- Dört kaynak adres bütün TradingView kullanıcılarının ortak adresleridir. Bu yüzden hız sınırı (dakikada 30) yalnızca
  **token'ı doğru** isteklerde sayılır: adresini öğrenen başka bir TradingView kullanıcısı senin alert'lerini 429'a
  düşüremez. Token'sız/yanlış token'lı istekler reddedilir; bot bunları sayar ve en fazla **saatte bir** Telegram'a
  bildirir (token'ı değiştirdikten sonra bir alarmı eski token'la unutmuşsan böyle fark edersin).

Başlığın doğru geldiğini kontrol et: TradingView'dan ilk alert'ten sonra `journalctl -u propbot | grep webhook_`
satırlarında `"event": "webhook_accepted"` ve `client_ip` alanında dört TradingView adresinden biri görünmeli.
`webhook_rejected` + `"code": "ip_not_allowed"` görüyorsan `client_ip` hangi adresin okunduğunu söyler (boşsa vekil
başlığı hiç yazmamıştır).

## 8. TradingView alarmları

Her strateji için (ve heartbeat göstergesi için) **bir** alarm. **Bir `strategy_id`'nin tek kaynağı olmalı:** aynı
script'i aynı sembolde iki grafikte alarmlama (bot iki akışı tek işlem sanar; aynı bardaki ikinci alert "yinelenen"
diye düşer).

**Master ile bağımsız script'ler yan yana çalışabilir** (kullanıcı kararı 47). Master'ın bacakları kendi kimliklerini
gönderir: S1 = `master_ny_orb_fvg`, S2 = `master_asian_sweep`; bağımsız NY Open ve Asian Sweep `ny_orb_fvg` ve
`asian_sweep` göndermeye devam eder. Mesaj başlığında "Master NY ORB FVG" / "NY ORB FVG" diye ayrılırlar. Dikkat:
- İki script aynı barda aynı kurulumu görürse **iki giriş mesajı** gelir ve günlük bütçede **ikisi de** sayılır. İkisini
  birden almayacaksan almadığını `/atladim <id>` ile bildir.
- Her script'in stop güncellemesi ve çıkışı kendi girişine bağlanır (mesajın son satırındaki "giriş id").
- Master'ı bu sürümden önce alarmladıysan: script'i TradingView'a yeniden yapıştır ve **alarmını silip yeniden kur**
  (eski alarm eski kimlikleri göndermeye devam eder).

Alarmı kurduğun grafiğin sembolü venue profilindeki `signal.tv_symbols` listesinde olmalı (3.3).

1. Script'in **Inputs → Webhook token** alanına `.env`'deki `TV_WEBHOOK_TOKEN` değerini yaz.
2. Alarm oluştur → Condition: strateji için **"alert() function calls only"**, `pine/heartbeat_indicator.pine` için
   **"Any alert() function call"**.
3. Notifications → **Webhook URL**: `https://…/tv/webhook`. Mesaj kutusu kullanılmaz. **Yalnızca Webhook URL işaretli
   olsun:** alert mesajı token'ı içerir; e-posta, uygulama bildirimi, pop-up ya da "plain text" açıksa token o kanallara
   (posta kutusu, telefonun kilit ekranı) kopyalanır.
4. Alarmın bitiş tarihini `config/tv_alerts.yaml` → `alerts` altına yaz; bot bitişten 7 gün önce hatırlatır:
   ```yaml
   alerts:
     - {name: "heartbeat MES1! 1m", expires_on: 2027-01-12}
     - {name: "master MES1! 1m", expires_on: 2027-01-12}
   ```
5. Girdi değiştirirsen alarmı yeniden kur (alarm, oluşturulduğu andaki girdilerle çalışır).

Heartbeat göstergesini stratejilerle **aynı sembolün** 1 dakikalık grafiğine ekle. Saat başı bir mesaj gönderir; izlenen
pencerede 75 dakika hiçbir alert gelmezse bot "TradingView alarm hattı sessiz" uyarısı yollar. Tatil ve erken kapanış
günlerinde bu uyarı beklenen bir şeydir.

### 8.1 Token'ı kimler görebilir
- **Grafik:** yedi Pine dosyasının hepsinde "Webhook token" girdisi `display = display.none` ile tanımlıdır (kullanıcı
  kararı 45): değer, grafikte script adının yanındaki durum satırında yazmaz. Bu, TradingView'da derlenip gözle
  doğrulanana kadar varsayımdır (doğrulama listesi H): script'i yapıştırdıktan sonra token'ı gir ve durum satırında
  görünmediğine bak. Görünüyorsa paylaşmadan önce grafik ayarlarından durum satırındaki girdileri kapat ve Claude
  Code'a bildir. Girdi, script'in **Inputs** penceresinde her zaman görünür; ekran paylaşırken o pencereyi açma.
  Script'in eski sürümü grafikte duruyorsa token hâlâ durum satırındadır: yeni sürümü yapıştır.
- **Alarm bildirimleri:** 3. adım (yalnızca Webhook URL).
- **TradingView Alert Log:** mesajların tamamı (token dahil) hesabında durur; hesabını 2FA ile koru.
- Token bir giriş bilgisi değildir, ama token'ı **ve** webhook adresini bilen biri kendi TradingView alarmıyla sana
  sahte sinyal gönderebilir (TradingView'ın dört kaynak adresi bütün kullanıcılarının ortak adresidir). Bot emir
  vermez; risk, sahte bir mesaja bakıp elle işlem açmandır. Sızdığından şüphelenirsen hemen yenile (8.2).

### 8.2 Token yenileme
İzlenen pencerelerin dışında yap; arada gelen eski token'lı alert'ler reddedilir.

1. Yeni değer üret: `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
2. `nano .env` → `TV_WEBHOOK_TOKEN`'ı değiştir → `sudo systemctl restart propbot`.
3. TradingView'da **her** script'in (stratejiler + heartbeat) "Webhook token" girdisine yeni değeri yaz.
4. **Her alarmı sil ve yeniden kur** (alarm, oluşturulduğu andaki girdilerle çalışır; girdiyi değiştirmek yetmez).
5. Doğrula: sonraki saat başından sonra `/saglik` → "son heartbeat" yeni olmalı. Unutulan bir alarm ilk tetiklendiğinde
   eski token'la gönderir; bot bunu "kimliği doğrulanamadan reddedildi" alarmıyla bildirir (saatte en çok bir alarm).

## 9. Duman testi

Sunucunun kendisinde, vekili atlayarak (başlığı elle yazıyoruz; bu yalnızca `127.0.0.1`'den mümkündür):

```bash
read -rs TOKEN
NOW_MS=$(( $(date +%s) / 60 * 60000 - 60000 ))           # bir önceki dakikanın açılışı
curl -s -X POST http://127.0.0.1:8000/tv/webhook -H 'X-Forwarded-For: 52.89.214.238' \
  -d "{\"v\":1,\"token\":\"$TOKEN\",\"strategy_id\":\"heartbeat\",\"symbol\":\"TEST\",\"tf\":\"1\",\"bar_time\":$NOW_MS,\"action\":\"heartbeat\"}"
unset TOKEN
```

Beklenen: `{"status":"queued"}` (aynı komutu yinelersen `{"status":"duplicate"}`). Sonra Telegram'da `/saglik`:
"son heartbeat" birkaç saniye önce görünmeli. Yanlış token → `{"error":"unauthorized"}`; başlıksız →
`{"error":"forbidden"}`.

Uçtan uca test TradingView'dan yapılır: heartbeat alarmını kur, saat başını bekle, `/saglik`'a bak.

## 10. Günlük işletim

| Komut | Ne yapar |
|---|---|
| `/durum` | mod, duraklatma/KILL durumu, kuyruk, bugünkü sinyaller, son alert ve heartbeat |
| `/risk` | işlem başı risk, günlük bütçe (temkinli sayım), bugünkü girişler ve durumları |
| `/pnl` | Faz 1'de emir yok: iletilen giriş sayısı ve sayılan risk |
| `/bakiye` | panelden **beyan ettiğin** (yoksa varsayılan) bakiye ve özsermaye, Faz 1 / Faz 2 hedef ilerlemesi, toplam kayıp tamponundan kalan ve, gün başı bakiyesini aynı prop gününde girdiysen, günlük limitten kalan (tutar ve yüzde), botun günlük bütçe defteri. Ölçüm değildir: bot hesabını görmez; değerleri panelden girersin (§13.5 "Bakiye"). Değer almaz |
| `/atladim [id]` | almadığın girişin riskini bütçeden düşer **ve o girişin stop/çıkış mesajlarını keser** (id yoksa: sana ulaşmış son giriş). Yanıt hangi girişin işaretlendiğini söyler. Daha yeni bir girişin mesajı "belki ulaştı" durumundaysa tahmin yürütmez, id ister. id baştaki sıfırla yazılmaz (`/atladim 7`, `07` değil) |
| `/aldim <id>` | `/atladim`'ı (ya da "iletilemedi" işaretini) geri alır |
| `/duraklat` · `/devam` | yeni giriş sinyallerini durdurur / sürdürür (stop, çıkış ve iptal mesajları her zaman gelir) |
| `/kill <PIN>` | yeni girişleri kalıcı keser; açık pozisyonu **sen** kapatırsın. Geri dönüş: `/devam <PIN>`. PIN içeren mesajı bot siler; silemezse uyarır. 6+ haneli sayı içeren **her** mesaj da (PIN olsun olmasın) silinir |
| `/mod` | çalışan mod (`signal`); diğer modlar bu sürümde kilitli |
| `/saglik` | çalışma süresi, kuyruk, gecikme medyanı, reddedilen istek sayaçları, saat kontrolü, kural tazeliği |

- **Günlük bütçe temkinlidir:** iletilen her giriş, o prop günü boyunca kaybetmiş gibi sayılır (bot dolumu ve sonucu
  bilmez). Almadığın sinyali `/atladim` ile bildir; yoksa sonraki sinyaller "bütçe yetersiz — ATLA" diye gelir.
- **Mesajdaki seviyeler puan mesafesidir.** TradingView grafiği (ör. MES vadeli) ile FTMO `US500.cash` fiyatı aynı
  değildir; stop ve TP'yi **emirle birlikte**, kendi giriş fiyatına göre gir. Geçerlilik süresi dolduysa ya da
  TradingView'daki fiyat mesajdaki aralığın dışındaysa atla.
- **Stop güncellemeleri de mesafe olarak gelir** ("stop = kendi giriş fiyatın −3.50 puan"). Bot, stop'unu genişletecek
  bir güncellemeyi iletmez; "[UYARI] … mevcut stop'unu KORU" yazar (değişmez kural 2).
- **Stop ya da TP TradingView'da dolunca mesaj gelmez.** FTMO'daki pozisyonun hâlâ açıksa seans sonunda kendin kapat.
- **Limit giriş (Silver Bullet):** TradingView'daki limit dolup senin FTMO emrin dolmayabilir (başka enstrüman, başka
  fiyat). O durumda İPTAL mesajı gelmez; TradingView işlemi stop/TP ile kapanırsa hiç mesaj gelmez. Emrin İPTAL ya da
  ÇIKIŞ mesajına kadar, en geç seans sonuna kadar bekler; o anda hâlâ bekliyorsa **sil**. MT5 bekleyen emre son kullanma
  süresi tanımlamaya izin veriyorsa (terminalde doğrula) emri girerken seans sonunu yaz.
- **`/atladim`, `/aldim` ve `/devam` mesajlarda dokunulabilir bağlantı değildir** (kopyalanır ya da elle yazılır):
  dokununca gönderilen çıplak `/atladim` son girişin riskini bütçeden düşerdi; çıplak `/devam` bilerek koyduğun
  duraklatmayı kaldırırdı. `/duraklat`, `/durum` gibi yalnızca durduran ya da okuyan komutlar dokunulabilir kalır.
- **Kurallar 30 günden eskiyse** (`rules_verified_at`) giriş sinyalleri **kesilmez**: her giriş mesajının başına
  "[KURALLAR DOĞRULANMADI …]" satırı eklenir ve günde bir alarm gelir (kullanıcı kararı 32). Boyut ve bütçe o sırada
  doğrulanmamış kurallara göre hesaplanır; kuralları doğrulayıp tarihi güncelleyene kadar mesajlara bu gözle bak.
- **Yeniden başlatma alarmı:** bot izlenen pencerede yeniden başlarsa "[ALARM] Bot … yeniden başladı" yazar (en çok 30
  dakikada bir). "… alarmından beri N. kez" diyorsa servis çöküp duruyor demektir: `journalctl -u propbot -n 100`.
- **`/duraklat` ve `/kill` gecikmeli ulaşsa da uygulanır**; `/devam`, `/atladim`, `/aldim` 60 saniyeden eskiyse reddedilir.
- **Yarım gün / erken kapanış:** seans sonu `exit` alert'ine güvenme; kapanıştan önce elle düzleştir (açık bulgu 18).
- **Haftalık:** `journalctl -u propbot --since "7 days ago" | grep -c webhook_rejected`, `uv run propbot signals report`.
- **30 günde bir:** FTMO kurallarını resmi sayfadan yeniden doğrula (`rules_verified_at`).
- **Yedek:** `sqlite3 data/propbot.db ".backup 'data/yedek-$(date +%F).db'"` (bot çalışırken güvenlidir).
- **Güncelleme** (izlenen pencere dışında): `git pull && uv sync --frozen --no-dev && uv run propbot config check &&
  sudo systemctl restart propbot`. Ardından `systemctl status propbot` ve Telegram'da `/saglik` ile çalıştığını doğrula:
  `config check` veritabanını denetlemez. **2026-11-16 sürümü veritabanı şemasını değiştirdi:** daha eski bir sürümle
  oluşturulmuş `data/propbot.db` ile servis başlamaz, 5 saniyede bir yeniden dener ve Telegram'a hiçbir şey yazamaz
  (11. bölüm, "şema sürümü uyuşmuyor" satırı).

## 11. Sorun giderme

| Belirti | Olası neden | Bakılacak yer |
|---|---|---|
| Bot başlamıyor: "chmod 600" | `.env` başkalarınca okunabilir | `chmod 600 .env` |
| `systemctl status`: `status=203/EXEC`, servis 5 sn'de bir yeniden deniyor | servis kullanıcısı `.venv/bin/propbot`'u ya da yorumlayıcıyı çalıştıramıyor (yorumlayıcı başka kullanıcının ev dizininde; `ProtectHome=true` açık) | `readlink -f .venv/bin/python`; birimdeki `User=` ve `ProtectHome` (4. bölüm) |
| Bot başlamıyor: config hatası | YAML'da tavan aşımı, bilinmeyen anahtar, yanlış tip | `uv run propbot config check` |
| TradingView alert'i geliyor, Telegram'a düşmüyor | bot duraklatılmış / KILL; bütçe dolu; sinyal bayat | `/durum`, `/risk` |
| Günlükte `ip_not_allowed` (403) | vekil başlığı yazmıyor; TradingView IP listesi değişmiş; ufw/Caddy listesi eski | 7. bölüm; `config/tv_alerts.yaml` |
| Telegram'da "kimliği doğrulanamadan reddedildi" · günlükte `bad_token` (401) | Pine girdisindeki token ≠ `.env`; alarm eski girdiyle kurulmuş; başkası adresini deniyor | her alarmın "Webhook token" girdisi; alarmı yeniden kur |
| Günlükte `bad_json` (400) | sembol adı düz `BORSA:SEMBOL` değil (grafikte uzatılmış seans / ayarlama açık) ve JSON bozuluyor | TradingView Alert Log'daki mesaj |
| Telegram'da "dakikada 30 istekten fazlasını gönderiyor" (429) | bir alarm döngüde ya da aynı alarm birkaç kez kurulmuş | TradingView Alerts paneli |
| "[SİNYAL — ATLA] Sunucu saati TradingView ile uyuşmuyor" | sunucu saati geride | `chronyc tracking`; `sudo systemctl restart chrony` |
| "[SİNYAL — ATLA] Sembol kabul listesinde değil (…)" | alarm, listede olmayan bir grafikte kurulu; ya da TradingView sembolü listedekinden farklı yazıyor (önek, büyük/küçük harf) | parantezdeki yazım. Ölçeği `US500.cash` ile aynıysa `signal.tv_symbols`'a o yazımla ekle, `config check`, yeniden başlat (3.3); değilse alarmı doğru grafiğe kur |
| "[ALARM] … alert'i geldi (id …), ama sembol kabul listesinde değil" | listede olmayan bir grafikten stop/çıkış/iptal geldi ve botun ilettiği bir girişi yok | TradingView Alerts panelinde o alarmın sembolü; o grafiğe bakarak elle aldığın pozisyon varsa stop/çıkışı TradingView'dan izle |
| "[SİNYAL — ATLA] Stop çok dar" | stop mesafesi `signal.min_stop_points`'ten (1,5 puan) küçük | beklenen davranış; sık oluyorsa stratejinin stop girdileri (buffer) çok küçük |
| "[İLETİM BELİRSİZ]" | Telegram yanıtı gecikti; mesaj ulaşmış olabilir | sinyali gördüysen bir şey yapma; görmediysen `/atladim <id>` |
| "Sinyal işlenemedi" alarmı | o sinyalde yazılım hatası; kuyruk devam eder | `journalctl -u propbot \| grep signal_processing_failed`; Claude Code'a bildir |
| Telegram'da "Geçersiz alert gövdesi" | script eski sürüm; desteklenmeyen zaman dilimi (günlük+); sembol adında beklenmeyen karakter; "(alanlar: stop)" ise stop girişle aynı fiyata yazılmış (tick yuvarlamasından sonra sıfır mesafeli, yani aşırı dar stop — bu alert kaydedilmez, raporda da görünmez) | mesajdaki alan adları |
| "TradingView alarm hattı sessiz" | alarm durmuş ya da süresi dolmuş; TradingView kesintisi; tatil | TradingView Alerts paneli |
| "[ALARM] Bot … yeniden başladı" | servis yeniden başlatıldı (güncelleme) ya da çöktü; "N. kez" yazıyorsa çökme döngüsü | `journalctl -u propbot -n 100`; o aralıkta alert geldiyse TradingView Alert Log |
| "[ALARM] Bot … arasında kapalıydı" | sunucu/servis 90 saniyeden uzun kapalı kaldı | `systemctl status propbot`, `journalctl -u propbot`; TradingView Alert Log |
| "[BAYAT SİNYAL]" sık (ya da her girişte) geliyor | **TradingView verisi gecikmeli** (gerçek zamanlı abonelik yok); sunucu saati kaymış; ağ gecikmesi | `/saglik` → "bar kapanışı → alım" medyanı dakikalar mertebesindeyse veri gecikmelidir (1. bölüm); saniyelerse `chronyc tracking` |
| "Hangi girişi atladığın belli değil" | çıplak `/atladim` yazdın, ama daha yeni bir girişin mesajı sana ulaşmış da olabilir, ulaşmamış da | hangisini kastettiysen id ile yaz: `/atladim <id>` |
| "[ALARM] Telegram'dan gelen N mesaj okunamadı ve atlandı" | Telegram, kütüphanenin tanımadığı biçimde bir mesaj gönderdi (yeni bir mesaj türü, ya da biri bota öyle bir şey yazdı) | komutun yanıtsız kaldıysa yeniden gönder; sık oluyorsa python-telegram-bot sürümü yükseltilmeli (Claude Code'a bildir) |
| "[ALARM] Telegram güncellemeleri okunamıyor" | komutlar işlenmiyor olabilir (`/duraklat`, `/kill` dahil) | `journalctl -u propbot -n 50`; sinyalleri durdurman gerekirse `sudo systemctl stop propbot` |
| `HATA: … dinlenemiyor` | port başka bir süreçte (çoğunlukla zaten çalışan servis) | `ss -ltnp \| grep 8000`; elle ikinci bir `propbot serve` başlatma |
| `HATA: bu veritabanıyla çalışan başka bir propbot serve var` | servis çalışırken elle bir kopya daha başlatıldı | `systemctl status propbot`; kopya hiçbir şeye dokunmadan çıkar |
| `HATA: kilit dosyası açılamıyor` | `data/` klasörü yok ya da servis kullanıcısına ait değil | `mkdir -p data && chmod 700 data`; klasörün sahibi birimdeki `User=` olmalı |
| `HATA: bu Telegram botuyla çalışan başka bir propbot serve var` | bu makinede aynı `TELEGRAM_BOT_TOKEN` ile bir kopya zaten çalışıyor (çoğunlukla systemd servisi) | `systemctl status propbot`, `pgrep -af "propbot serve"`; kopya hiçbir şeye dokunmadan çıkar. Deneme için ayrı bot (4. bölüm) |
| "[ALARM] Bu PropBot kopyası (…) BEKLEMEDE" · günlükte `telegram_standby` | aynı token'la başka bir süreç (başka makine, konteyner, başka bir program) dinliyor ve bu kopya ona yol verdi: ya yeni gelen buydu, ya da iki dakika boyunca öbür dinleyici yüzünden hiç güncelleme alamadı. Kopya çalışıyor, ama komut almıyor ve giriş sinyali iletmiyor | hangi kopya çalışmalıysa öbürünü durdur, sonra bu kopyayı yeniden başlat (`sudo systemctl restart propbot`); yaklaşık bir dakika sonra "yeniden ETKİN" bildirimi gelmeli. Başka kopyan yoksa token'ı yenile (BotFather → /revoke) |
| "[SİNYAL — ATLA] … Bu kopya BEKLEMEDE" | yukarıdaki bekleme sürüyor: kopya yeniden başlatılmadı, ya da yeniden başlatıldığında öbür dinleyici hâlâ oradaydı ("yine BEKLEMEDE" alarmı) | üst satırdaki adımlar (öbür kopyayı durdur, bu kopyayı yeniden başlat). Beklemek yetmez: bekleme kendiliğinden bitmez |
| "[SİNYAL — ATLA] … Bu kopya beklemeden çıkıyor" | kopya yeniden başlatıldı, yeniden dinliyor ve başka dinleyici kalmadığını doğruluyor (yaklaşık bir dakika) | **yeniden başlatma, bekle:** "yeniden ETKİN" bildirimi gelince girişler açılır. Onun yerine "yine BEKLEMEDE" alarmı gelirse öbür kopya hâlâ dinliyor demektir (alarm 5 dakikada en çok bir kez gelir: iki dakika içinde ne ETKİN ne alarm geldiyse kopya yine beklemededir) |
| "[ALARM] Bu PropBot kopyası (…) yeniden başlatıldı, ama … yine BEKLEMEDE" | beklemedeki kopyayı yeniden başlattın, ama aynı token'la öbür süreç hâlâ dinliyor | önce öbür süreci gerçekten durdur (`systemctl status`, `pgrep -af "propbot serve"` her makinede; PropBot dışı bir program da olabilir), sonra bu kopyayı yeniden başlat. Bulamıyorsan token'ı yenile (BotFather → /revoke) |
| "[İLETİLEMEDİ — ATLA] … (bu kopya BEKLEMEDE)" ya da "[İLETİM BELİRSİZ] … bu kopya BEKLEMEDE olduğu için yeniden gönderilmedi" | kopya beklemeye geçtiği anda kutuda bir giriş mesajı bekliyordu; gönderilmedi | ilki: bir şey yapma. İkincisi: mesaj sana ulaşmış olabilir; girmediysen, kopya yeniden ETKİN olduktan sonra `/atladim <id>` |
| Komut yanıtı "Bu kopya BEKLEMEDE … UYGULANMADI" ya da yanıtın sonunda "[BEKLEMEDE] … ULAŞMADI" | komut, beklemeye geçmekte olan kopyaya düştü | komutu yeniden gönder; çalışan kopya yanıtlar |
| "[ALARM] Aynı bot token'ıyla başka bir süreç güncelleme çekiyor" | bu kopya çalışırken aynı token'la ikinci bir süreç dinlemeye başladı | ikinci kopyayı durdur; `/durum` ile durumu kontrol et, o sırada gönderdiğin komutu yeniden gönder. Başka kopyan yoksa token sızmıştır: BotFather → /revoke, `.env`, PIN |
| `/kill` "KILL etkin" dedi ama sinyaller gelmeye devam ediyor | komutu başka bir makinedeki ikinci kopya aldı (yanıtın sonunda "[BEKLEMEDE]" notu vardır) ya da ikinci kopya 3 saniyelik bekletmeden sonra ortaya çıktı | yukarıdaki alarmlar; fazla kopyayı durdur, `/kill <PIN>`'i yeniden gönder ve `/durum` ile doğrula |
| `HATA: veritabanı şema sürümü uyuşmuyor: beklenen 3, okunan '1'` (ya da `'2'`) · `systemctl status`: servis 5 sn'de bir yeniden deniyor | `data/propbot.db` bu sürümden önce oluşturulmuş (yeni sonuç türleri eski dosyaya yazılamaz; geçiş desteği yok) | izlenen pencere dışında ve açık işlem yokken: `sudo systemctl stop propbot` → `mv data/propbot.db data/propbot-v1.db`; klasörde `propbot.db-wal` ya da `propbot.db-shm` kaldıysa onları da **aynı adla** taşı (`propbot-v1.db-wal`, `propbot-v1.db-shm`), yoksa son kayıtlar eski dosyadan eksik kalır → `sudo systemctl start propbot` → `/durum`. Yeni dosya boş başlar: **duraklatma ya da KILL etkindiyse komutu yeniden gönder**; o gün iletilmiş girişler bütçede artık sayılmaz; PIN kilidi ve alarm kısıtlamaları da sıfırlanır. Eski dosyayı bu sürümün `signals report` komutu okuyamaz (yalnızca `sqlite3` ile ya da eski sürümle) |
| `status=226/NAMESPACE` | birimdeki `ReadWritePaths` klasörü yok (depo yolu değişti ama satır değişmedi; `data/` oluşturulmadı) | birimdeki işaretli dört satır; `mkdir -p data` |
| `/saglik` yanıt vermiyor | Telegram token/sohbet kimliği yanlış; ağ yok | `journalctl -u propbot -n 50` |
| Mesajda "boyut hesaplanamadı" | venue profilinde `contract.*` boş | 3.3 |
| Panel: `HATA: --host '…' reddedildi: panel yalnızca loopback adresinde …` | `--host` loopback dışı bir adres | panel yalnızca `127.0.0.1` / `::1`; uzaktan SSH tüneli (13. bölüm) |
| Panel: `HATA: 127.0.0.1:8787 dinlenemiyor` | port başka bir süreçte (ikinci bir panel?) | `ss -ltnp \| grep 8787`; ya da `--port <numara>` (tünelde de aynı numara) |
| Panel sayfası 421 "Host başlığı bu panele ait değil" | tarayıcı paneli başka bir adla açtı: SSH tünelinde iki uçta farklı port (`-L 9000:127.0.0.1:8787`), bir alan adı ya da makinenin ağ adresi | iki uçta aynı port: `ssh -L 8787:127.0.0.1:8787 …` ve `http://127.0.0.1:8787/`; `localhost` ve `[::1]` de kabul edilir |
| Panel: 400 "Host başlığı bu panele ait değil" ya da güvenlik başlıksız düz 400 | `Host` başlığı eksik ya da yinelenmiş (yinelenmişse uvicorn isteği uygulamaya gelmeden kendi 400'üyle reddeder) | tarayıcıdan olmaz; elle yazılmış istek (açık bulgu 76) |
| Panel aksiyonu 403 "Origin/Referer bu panel değil" | form başka bir sekmeden/siteden ya da farklı adresle açılmış sayfadan gönderildi | paneli adres çubuğundan aç, formu oradan gönder |
| Panel aksiyonu 403 "form belirteci eksik ya da geçersiz" | panel yeniden başlatıldı (belirteç süreç başınadır) ya da sayfa çok eski | sayfayı yenile, yeniden dene |
| Panel aksiyonu 409 "yapılmadı" | yanlış / eksik PIN, PIN kilidi (5 yanlış → 15 dk, Telegram ile ortak), KILL yokken "KILL'i kaldır", KILL sürerken Devam, BEKLEMEDE kopyanın veritabanında özet ya da bakiye | sayfadaki yanıt metni Telegram'ın vereceği yanıttır |
| Panel aksiyonu 503 "Hiçbir şey değiştirilmedi" | veritabanı o anda kilitli (5 sn bekleme doldu) | yeniden dene |
| Panel aksiyonu 500 "sonucu bilinmiyor" | komut çalıştı ama bayraklar geri okunamadı | `/durum` ile Telegram'dan kontrol et |
| Panel: "Telegram bildirimi giden kutusuna YAZILAMADI" | aksiyon (bayrak) yazıldı, bildirimi yazılamadı (iki ayrı işlem; açık bulgu 73) | durum yine de değişti; `/durum` ile doğrula |
| Panel: "veritabanı yok — propbot serve hiç çalışmamış olabilir" | `data/propbot.db` yok ya da yeniden adlandırıldı | panel dosya oluşturmaz; `propbot serve` oluşturur. `--db` yolunu kontrol et |
| Panel: "veritabanı dosyası boş" | 0 baytlık dosya; `serve` şemayı henüz yazmadı | panel dosyaya dokunmaz; `serve`'i başlat |
| Panel: "veritabanı şu an kilitli" | başka bir süreç uzun bir yazma yapıyor | sonraki yenilemede düzelir; sürerse `serve` günlüğü |
| Panel: "veritabanı açılamıyor/okunamıyor: … şema sürümü uyuşmuyor" | eski sürümle oluşturulmuş dosya | yukarıdaki "şema sürümü uyuşmuyor" satırı; panel de aynı dosyayı açmayı reddeder |
| Panel: "kontroller: KAPALI, panel salt-okunur — …" | sırlar okunamadı (`.env` yok, izinler, eksik değer) ya da `config/tv_alerts.yaml` okunamadı | gerekçe başlangıç satırında yazar; 3.2, 3.3 |

## 12. Kabul testi (SPEC §5.7)

1. Başlangıç: stratejiler TradingView'da derlenmiş (Faz 0 doğrulama listesi), alarmlar kurulu, heartbeat çalışıyor.
2. **10 işlem günü** boyunca servisi izlenen pencerelerde yeniden başlatma.
3. Her gün TradingView → Alerts panelinde **bütün** alarmların "Active" olduğuna bak: heartbeat yalnızca kendi alarmının
   ve webhook yolunun çalıştığını gösterir; durmuş tek bir strateji alarmı hattı sessizleştirmez (açık bulgu 49).
4. Her gün sonunda TradingView → Alerts → Log'u dışa aktar ve bot kaydıyla karşılaştır:
   ```bash
   uv run propbot signals report --since 2026-12-01 --csv reports/sinyaller.csv
   ```
   Ölçütler: kaçan sinyal 0, çift mesaj 0, uçtan uca medyan gecikme (bar kapanışı → Telegram) < 5 sn.
   Rapordaki "iletilen giriş" yalnızca mesajı Telegram'a **gönderilmiş** girişleri sayar; "ulaşmayan" sütunu ve "Telegram
   teslimi" satırı süresi dolan / reddedilen mesajları gösterir. Bunlardan biri bile varsa §5.7 satırı "SAĞLANMADI",
   bekleyen mesaj varsa "EKSİK" yazar (medyan yalnızca gönderilen mesajlardan hesaplandığı için tek başına yetmez).
   CSV'deki `delivery` sütunu her sinyalin mesajına ne olduğunu söyler. İşlenemeyen (`hata`) bir sinyal de ölçütü
   "SAĞLANMADI" yapar, kuyrukta bekleyen sinyal "EKSİK". Koşu sırasında `/duraklat` ya da `/kill` kullanırsan o anda
   bekleyen giriş mesajları düşürülür ve onlar da "ulaşmayan" sayılır: kabul koşusunu duraklatmadan yürüt.
5. Sonuçları (rapor çıktısı + TradingView Alert Log sayıları) Claude Code oturumuna yapıştır.

## 13. Yerel web paneli (Faz 2; ADR-0009, SPEC §6.8)

Panel, botun durumunu ve Faz 2 raporlarını tarayıcıda gösteren ayrı bir süreçtir. Emir göndermez, hiçbir yapay zekâ
ya da dış kaynak çağrısı yapmaz, `serve`'den bağımsızdır: panel çökerse sinyal hattı etkilenmez, `serve` kapalıyken de
raporlar görülür. Panel için systemd birimi yoktur; gerektiğinde elle başlatılır.

### 13.1 Başlatma
```bash
uv run propbot dashboard            # http://127.0.0.1:8787/  · durdurmak için Ctrl+C
```
Seçenekler: `--port` (8787), `--host` (yalnızca `127.0.0.1` ya da `::1`; başka adres reddedilir), `--db`
(`data/propbot.db`), `--config-dir` (`config`), `--venue` (tek profil varsa gerekmez), `--env-file` (`.env`) ya da
`--no-env-file` (sırlar yalnızca ortam değişkenlerinden), `--reports-dir` (`reports`), `--log-level`. Başlangıç satırları
adresi, venue'yu, veritabanını ve kontrollerin açık mı salt-okunur mu olduğunu (gerekçesiyle) yazar. Erişim günlüğü
kapalıdır; PIN ve sırlar loglanmaz.

### 13.2 Ne gösterir
- **Canlı** (`/`; canlı bölüm 5 sn'de bir yenilenir, sekme gizliyken durur, bağlantı yoksa "bağlantı yok" der):
  bot durumu (KILL > BEKLEMEDE > DURAKLATILDI > ETKİN; kurulu öbür bayraklar yanında) ve `serve`'in canlılığı (son
  90 sn'de yaşam işareti); bakiye (varsayılan `initial_balance` "varsayılan" etiketiyle ya da elle girilen değer,
  prop günü değişince "güncel değil"); hedef ilerlemesi; günlük tampon (botun risk defteri ve beyan edilen günlük kayıp)
  ve toplam kayıp tamponu; son 7 günün sinyalleri (en çok 1000 satır okunur, 25'i gösterilir) ve sinyal kayıtlarından
  türetilen açık/kapalı işlemler (en çok 50). Bunlar **sinyal kayıtlarıdır, dolum değildir**: bot emir göndermez ve
  işlemlerini bilmez. Ölçülmemiş değer ölçülmüş gibi gösterilmez.
- **Analiz** (`/analiz`): `reports/` altındaki raporlar (her tür ve etiket için en yenisi): Go/No-Go, Monte Carlo,
  backtest, maliyet matrisi, walk-forward, parite, veri doğrulama. Panel hüküm hesaplamaz; GEÇTİ/KALDI yalnızca Go/No-Go
  raporundan gelir. Okuma kılavuzu: `docs/backtest.md`.
- Panel veritabanını yazma kilidi almadan tek bir anlık görüntüyle okur ve dosyayı hiçbir zaman **oluşturmaz**: yoksa
  "veritabanı yok", 0 baytsa "boş" der ve dokunmaz. Dosya yeniden adlandırılır ya da silinirse (11. bölümdeki şema
  geçişi) panel bunu bir sonraki yenilemede görür; eski dosyaya yazmaz.

### 13.3 Salt-okunur açılış
Kontroller şu durumlarda kapalıdır ve sayfa nedenini yazar: sırlar okunamadı (`.env` yok, `chmod 600` değil ya da bir
değer eksik), `config/tv_alerts.yaml` okunamadı, veritabanı yok / boş / okunamıyor / şema sürümü uyuşmuyor. PIN kilidi
sürerken PIN isteyen düğmeler devre dışıdır. BEKLEMEDE bir kopyanın veritabanında (ADR-0004) özet ve bakiye
aksiyonları reddedilir; Telegram'da olduğu gibi yalnızca KILL ve Duraklat uygulanır.

### 13.4 Uzaktan bakmak: SSH tüneli, iki uçta aynı port
Panel yalnızca loopback'te dinler (varsayılan `127.0.0.1`); Caddy'ye ya da ufw'ye **eklenmez**. **Kullanıcı onayı
(2026-11-19):** panelin yalnızca `127.0.0.1` üzerinde kalması uygun bulundu, uzaktan erişim için SSH tüneli yeterlidir;
davranış değişmedi, başka adreste dinleme seçeneği yoktur (ADR-0009 karar 1). Başka bir bilgisayardan:
```bash
ssh -L 8787:127.0.0.1:8787 kullanici@sunucu      # kendi bilgisayarında; sonra tarayıcıda http://127.0.0.1:8787/
```
İki uçtaki port **aynı** olmalı: panel her istekte `Host` başlığını denetler (`127.0.0.1:<port>`, `localhost:<port>`,
`[::1]:<port>`); `-L 9000:127.0.0.1:8787` tarayıcıya `127.0.0.1:9000` yazdırır ve panel 421 ile reddeder. Başka port
gerekiyorsa paneli o portla başlat (`--port 9000`) ve tüneli `-L 9000:127.0.0.1:9000` kur.

**Çok kullanıcılı bir makinede çalıştırma:** panelde kimlik doğrulama yoktur. Aynı makinede oturum açabilen herkes
paneli açabilir ve Duraklat/Devam'ı kullanabilir (KILL ve kaldırılması PIN ister). Tarayıcıdaki başka sitelere karşı
koruma `Host`/`Origin` denetimi ve form belirtecidir; makinedeki başka kullanıcılara karşı koruma yoktur.

### 13.5 Aksiyonlar
| Düğme | Ne yapar | Ne ister |
|---|---|---|
| Duraklat / Devam Et | `/duraklat` / `/devam` ile aynı | onay kutusu |
| Acil Kapat (KILL) | `/kill <PIN>` ile aynı: yeni giriş sinyallerini keser | PIN |
| KILL'i kaldır | `/devam <PIN>` ile aynı; KILL yokken reddedilir (bilinçli bir duraklatmayı sessizce kaldırmasın) | PIN |
| Telegram Durum/Test Özeti Gönder | `/durum` ve `/saglik` özetini giden kutusuna yazar (panelin kendi süreç satırları çıkarılır) | — |
| Bakiye | güncel bakiye / özsermaye ve isteğe bağlı gün başı bakiyesi; "elle girildi · tarih" etiketiyle saklanır | onay kutusu |

- Aksiyonlar Telegram komutlarının kodundan geçer: PIN kilidi (5 yanlış → 15 dk) Telegram ile **ortaktır**, yanıt
  metni Telegram'ın vereceği metindir. Panel sonucu bayrakları geri okuyarak doğrular: 200 yapıldı, 409 yapılmadı,
  503 veritabanı meşgul (hiçbir şey değişmedi), 500 sonucu bilinmiyor.
- Her aksiyon giden kutusuna "[PANEL]" başlıklı, süresi dolmayan bir bildirim yazar; mesajı çalışan `propbot serve`
  gönderir. **`serve` çalışmıyorsa bildirim kutuda bekler** ve sonuç sayfası bunu söyler; aksiyonun kendisi (bayrak)
  yine de yazılmıştır. Duraklat/Devam/KILL/KILL'i kaldır/Özet ile bildirimi iki ayrı veritabanı işlemidir: bildirim
  yazılamazsa durum değişmiş kalır ve sayfa "YAZILAMADI" der (açık bulgu 73). Bakiye ve bildirimi tek işlemdir.
- **KILL ne yapar, ne yapmaz:** yeni giriş sinyallerini keser (stop, çıkış ve iptal mesajları gelmeye devam eder).
  Bot emir göndermediği için açık bir pozisyonu **kapatmaz**: pozisyon terminalindedir, onu sen kapatırsın. KILL'i
  kaldırmak PIN ister; hiçbir panel yolu onu PIN'siz kaldırmaz.

## 14. Faz 2 araçları

Veri dosyasından Go/No-Go raporuna kadar komutlar (`propbot data synth`, `data check`, `backtest`, `parity`,
`montecarlo`, `gonogo`) ve raporların nasıl okunacağı ayrı bir belgededir: `docs/backtest.md`. Bar dosyası biçimleri
(TradingView grafik verisi, MT5 "Export Bars", `--bar-tz NY+7`) o belgenin 2. bölümündedir. `reports/` ve `data/`
git'e girmez. İşlem başı risk kuralı (2026-11-19, ADR-0010): backtest karar koşuları, Monte Carlo ve Go/No-Go
`config/risk.yaml` → `risk_per_trade_pct` ile çalışır (Faz 1 mesajındaki lot önerisi gibi); Pine'daki %0,5 yalnızca
paritede ve `propbot backtest --pine-risk` karşılaştırma koşusunda kullanılır (`docs/backtest.md` 4.0).
