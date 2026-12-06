# ADR-0011 — Telegram `/bakiye`: beyan edilen hesap rakamları ve tek kopya hesap matematiği

Durum: onaylandı · 2026-11-28 · Karar: Oğuz (2026-12-06: mevcut uygulama onaylandı; yapılmayan maddeler için aşağıda
"Kullanıcı kararları") · İstek: Oğuz (2026-11-13: Telegram modülü ve yerel panel isteği; "önce kısa bir plan çıkar ve
onayımı beklemeden doğrudan uygula") · İlgili: SPEC §5.4, §6.8, §7.6, §8.1; değişmez kurallar 1, 6, 7, 10; ADR-0005,
ADR-0009

## Bağlam

Kullanıcının 2026-11-13 tarihli isteği iki arayüz katmanı istiyordu: bir Telegram modülü (işlem açılış/kapanış
mesajları R ve $ olarak, güncel bakiye, kalan FTMO günlük/toplam kayıp tamponu yüzde olarak, devre kesici uyarıları;
`/durum`, `/bakiye` ve acil `/kapat` komutları) ve bir yerel panel (bakiye, Faz 1/Faz 2 ilerlemesi, tamponlar, son
işlemler, Monte Carlo özeti; "Telegram Test Mesajı Gönder" ve "Acil Kapat (Flatten)" düğmeleri).

İsteğin büyük kısmı 2026-11-13 ile 2026-11-20 arasında başka oturumlarda, Faz 1 ve Faz 2'nin parçası olarak yapıldı
ve 2026-11-19'da onaylandı (SPEC §5.4, §6.8; ADR-0009). 2026-11-28'de istek, `main`'deki kodla madde madde
karşılaştırıldı (altı okuyucu, bir sentez, iki bağımsız doğrulayıcı). Sonuç:

- **Var:** tek yetkili sohbet, token'ın loglardan uzak tutulması, `/durum`; panelde bakiye, Faz 1/Faz 2 hedef
  ilerlemesi, günlük ve toplam tampon, sinyalden türetilen işlemler, Monte Carlo kartı, "Telegram Durum/Test Özeti
  Gönder", "Acil Kapat (KILL)".
- **Yoktu, kayıtlı bir karar da yoktu:** `/bakiye` ve kalan tamponların Telegram'da raporlanması. Bu ADR'nin konusu.
- **Yok ve şimdi yazılamaz:** aşağıda "Yapılmayanlar".

Panelde tampon hesabı ile Türkçe metin aynı fonksiyonlardaydı (`dashboard/live.py`). `dashboard` zaten `notify`'ı içe
aktardığı için Telegram komutu panelden içe aktaramaz.

## Seçenekler

- **Hesap nerede dursun:** (A) `notify`, `dashboard`'ı içe aktarsın: döngüsel bağımlılık. (B) Hesap komut modülüne
  kopyalansın: prop kuralı matematiğinin iki kopyası zamanla ayrışır. (C) **Sayıyı üreten saf fonksiyonlar alt
  katmana (`risk/`) insin, iki arayüz yalnızca biçimlendirsin.**
- **`/bakiye` neyi raporlasın:** (A) ölçülmüş değerleri: Faz 3'teki MT5 köprüsü olmadan yok. (B) **Panelin gösterdiği
  beyan edilmiş / varsayılan değerleri, kaynağının etiketiyle.** (C) Faz 3'e kadar hiçbir şey.
- **Bozuk kayıt:** (A) olduğu gibi bırak: elle bozulmuş bir kayıt paneli açılmaz hâle getiriyordu. (B) **Okuyan
  fonksiyon kaydı biçim olarak denetlesin, uymayanı reddetsin; ekran "okunamadı" desin.**

## Karar

1. **`src/propbot/risk/account.py`, saf modül** (biçimlendirme, G/Ç ve saat yok; `notify`, `dashboard`, `signals`,
   `store` içe aktarılmaz, bir test bunu tarar): saklanan kayıt (`ManualSnapshot`, `snapshot_text`,
   `parse_snapshot`), `current_prop_day`, `account_figures` (varsayılan ya da beyan; güncel değil; okunamadı),
   `target_progress`, `total_loss_buffer`, `daily_loss_limit_amount`, `declared_daily_loss`. Kural değerleri yalnızca
   venue profilinden gelir (kural 10). `dashboard/live.py` sayıları buradan alır; sözcükler, kaynak etiketleri ve
   çubuklar onda kalır. Firmanın günlük limit tutarı artık tek yerde hesaplanır.
2. **`/bakiye`, salt-okunur Telegram komutu.** Yanıt: bakiye ve özsermaye ile kaynağı; Faz 1 / Faz 2 hedef
   ilerlemesi; toplam kayıp tamponundan kalan (tutar ve yüzde, taban); gün başı bakiyesi beyan edildiyse firmanın
   günlük limitinden kalan (tutar ve yüzde, kayıp); botun kendi günlük bütçe defteri. Değer almaz: beyan panelden
   girilir. Tek veritabanı işlemi, hiçbir şey yazmaz; her yaşta yanıtlanır; BEKLEMEDE kopyada öbür rapor komutları
   gibi reddedilir. Emir kodu yoktur.
3. **Dürüstlük kuralı aynen geçerlidir** (ADR-0009 madde 5): bakiye "varsayılan" ya da "elle girildi · tarih"
   etiketiyle, prop günü değiştiyse "güncel değil" ekiyle yazılır; günlük satır "beyan" der; günlük kayıp bazı
   reset anındaki özsermayeye de bağlıysa kalan "en çok" diye yazılır; rakam taşıyan her yanıt "Bu değerler ölçüm
   değildir …" cümlesiyle biter. Güncel olmayan bir beyandan günlük kayıp hesaplanmaz.
4. **Biçim:** negatif oran, para tutarlarındaki tipografik eksiyle ve yüzde işaretinin önünde yazılır (`−%10`);
   sıfıra yuvarlanan oran ya da tutar işaret taşımaz. Bu yalnızca Telegram yanıtı içindir; panel metni değişmedi.
5. **Biçime uymayan kayıt "okunamadı"dır.** `parse_snapshot` kaydı biçim olarak denetler ve uymayanı yalnızca
   `ValueError` ile reddeder: en çok 256 karakter (biçimin kendisi 159'dan uzununu üretemez; denetim çözümlemeden
   önce yapılır, böylece iç içe parantez derinliği ve her yenilemedeki çözümleme işi de sınırlanır), tam olarak beş
   alan ve her biri bir kez, tam sayı sürüm, pozitif ve en çok 10^12 olan tutarlar (panelin formu virgülden önce en çok on iki hane alır;
   o büyüklüğe kadar float her kuruşu ayrı tutar, iki ondalıklı tutarlar ancak 2^46 ≈ 7×10^13'ten sonra çakışır) ve
   `datetime` aralığının iki gün içerisinde bir zaman damgası (gösterim bir günden kısa bir dilim kayması ve her iki
   yönde bir prop günü ekler). Önceden float'a sığmayan bir tutar, aralık dışı bir zaman damgası ya da
   binlerce iç içe parantez başka istisnalarla panelin canlı ekranını (kaydı düzeltecek formun bulunduğu sayfayı)
   düşürüyordu. Biçimi koruyup yalnızca bir rakamı değiştiren elle düzenleme bir beyandan ayırt edilemez: beyandır.

## Sonuçlar

- Panelin çıktısı yeniden düzenlemede değişmedi: gerçek uygulama eski ve yeni kaynakla 490 yanıtta bayt bayt aynı
  çıktıyı verdi; `account_view` eski modülle 270.701 durumda karşılaştırıldı (kenar değerler, rastgele, uç
  sondalar; ham float'lar bit bit) ve tek fark, `datetime`'ın tutamadığı zaman damgalarında, iki sürümün de hata
  verdiği yerde hata türüydü. Madde 5 bunun üstüne bilinçli bir davranış değişikliğidir (ayrı commit'ler): panelin
  kendi yazdığı kayıtlar etkilenmez, çünkü hep tam bu beş alanı taşırlar.
- `/bakiye` ile panel aynı fonksiyonlardan beslenir: aynı beyan, aynı tutarlar (25.000 rastgele beyanda satır satır
  karşılaştırıldı). Yanıttaki her sayı, günlük limitten kalan pay dahil, `risk/account.py`'den gelir. Üç sunum farkı
  bilerek var: günlük satırda panel **kullanılan** payı ("kayıp … (%17.6) · kalan …"), Telegram **kalan** payı
  ("kalan … (%82.4) · kayıp …") öne koyar; güncel olmayan ve gün başı bakiyesi taşımayan bir beyanda panel "gün başı
  bakiyesi girilmedi", Telegram "önceki prop gününden … yeniden gir" der; madde 4'teki biçim yalnızca
  Telegram'dadır (açık bulgu 91, 92).
- Değerler kullanıcının beyanıdır; yanlış girilirse yanlıştır. Faz 3'te köprünün hesap raporu aynı fonksiyonları
  ölçülmüş değerlerle besleyecek ve elle giriş kalkacak (ADR-0009).
- Telegram'ın komut kümesi bir salt-okunur komutla büyüdü (SPEC §5.4; yardım metni ve testte sabitlenen küme).

## Yapılmayanlar (2026-11-13 isteğinden) ve nedenleri

| İstek | Durum | Neden / ne açar |
|---|---|---|
| `/kapat` ve "Acil Kapat (Flatten)": tüm pozisyonları kapat | yazılmadı; Faz 3'e ertelendi | Emir gönderen koddur; `CLAUDE.md`: "Faz 3'e geç" denmeden yazılmaz. Bugün `/kill <PIN>` ve paneldeki "Acil Kapat (KILL)" yalnızca yeni giriş sinyallerini keser (ADR-0009 madde 8); SPEC §11, pozisyon kapatmayı Faz 3'te `/kill`'e bağlar |
| İşlem açılış / kapanış mesajı, R ve $ sonuçla | yazılmadı; Faz 3'e ertelendi | Dolum bilgisi ister; bot Faz 3 köprüsüne kadar dolum bilmez (ADR-0005). Bugün `[SİNYAL]` mesajı risk tutarını ve hedefin R katını taşır |
| Kayba dayalı devre kesici uyarıları | yazılmadı; Faz 3'e ertelendi | Gerçekleşen kayıp ister (Faz 3 risk motoru, SPEC §8.1). Bugünkü otomatik fren (günlük risk bütçesi) ve fail-closed durumlar `[SİNYAL — ATLA]` / `[ALARM]` ile bildirilir |
| `TELEGRAM_CHAT_ID` adı | değişmedi | Depodaki ad baştan beri `TELEGRAM_ALLOWED_CHAT_ID` (SPEC §5.4, `.env.example`). Karar (2026-12-06): ad olduğu gibi kalır, ikinci ad kabul edilmez |
| `src/propbot/ui/` | değişmedi | Panel `src/propbot/dashboard/` altında teslim edildi ve onaylandı (ADR-0009 madde 9) |
| Panelden doğrudan "Telegram Test Mesajı" | değişmedi | Panel bot token'ını kullanmaz; "Telegram Durum/Test Özeti Gönder" giden kutusuna yazar ve çalışan `serve` gönderir (ADR-0009 madde 7) |
| Ölçülmüş bakiye, faz bilgisi, işlem günü sayacı | yok; Faz 3'e ertelendi | Köprü olmadan ölçülemez; panel beyan edilen bakiyeyi gösterir. Hangi fazda olunduğu ve asgari işlem günü ilerlemesi gösterilmez. Karar (2026-12-06): ölçülmüş faz ve işlem günü ilerlemesi Faz 3 işidir |

## Kullanıcı kararları (2026-12-06)

1. **Mevcut uygulama onaylandı:** yukarıdaki kararlar 1–5, yani beyan edilen rakamları kaynağının etiketiyle
   raporlayan salt-okunur `/bakiye` ve tek kopya hesap matematiği (`src/propbot/risk/account.py`).
2. **Emir ve dolum gerektiren maddeler Faz 3'e ertelendi:** `/kapat` ve "Acil Kapat (Flatten)", R ve $ sonuçlu
   işlem açılış/kapanış bildirimleri, kayba dayalı devre kesici uyarıları, ölçülmüş faz ve işlem günü ilerlemesi
   (SPEC §7.6). Bu bir kapsam kararıdır, faz geçişi değildir: `CLAUDE.md` gereği "Faz 3'e geç" denmeden emir
   gönderen hiçbir kod yazılmaz.
3. **Olduğu gibi kalanlar:** `TELEGRAM_ALLOWED_CHAT_ID` değişken adı (ikinci ad okunmaz), `src/propbot/dashboard/`
   dizin yapısı ve giden kutusu üzerinden "Telegram Durum/Test Özeti Gönder" (panel bot token'ını kullanmaz;
   ADR-0009 madde 7).
