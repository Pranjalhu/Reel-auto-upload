# 📸 Instagram Reel Upload Bot (Telegram)

Telegram पर वीडियो + कैप्शन भेजो → Instagram पर Reel अपलोड → ✅ Done।

## फ़ीचर
- कोई भी यूज़र अपने Instagram अकाउंट जोड़ सकता है (यूज़रनेम / ईमेल / मोबाइल + पासवर्ड)
- एक यूज़र के कई अकाउंट — अपलोड से पहले बटन से चुनें या "सभी अकाउंट पर"
- 2FA (Authenticator/SMS/WhatsApp/बैकअप कोड) और Instagram सिक्योरिटी कोड (SMS/ईमेल) बॉट में ही डाल सकते हैं
- पासवर्ड व सेशन encrypted (Fernet) सेव, पासवर्ड वाला मैसेज तुरंत डिलीट
- 2GB तक की वीडियो (MTProto से डाउनलोड — Bot API की 20MB लिमिट नहीं)
- HEVC/MOV/MKV जैसी वीडियो अपने आप Instagram-लायक MP4 में बदल जाती है

## VPS पर लाइव करना (Ubuntu)
पहले https://my.telegram.org → API development tools से `API_ID` और `API_HASH` ले लें।

```bash
cd ~ && unzip igbot.zip -d igbot && cd igbot
sudo bash install.sh
```
स्क्रिप्ट BOT_TOKEN, API_ID, API_HASH पूछेगी और बॉट को systemd सर्विस बनाकर चालू कर देगी (रीबूट पर भी अपने आप चलेगा)।

## कमांड्स
| काम | कमांड |
|---|---|
| लॉग देखें | `journalctl -u igbot -f` |
| रीस्टार्ट | `systemctl restart igbot` |
| बंद करें | `systemctl stop igbot` |
| टोकन बदलें | `nano .env` फिर `systemctl restart igbot` |

⚠️ `.env` का `SECRET_KEY` कभी न बदलें — वरना सेव अकाउंट डिक्रिप्ट नहीं होंगे।

## बॉट में इस्तेमाल
1. `/add` → यूज़रनेम → पासवर्ड (कोड माँगे तो कोड भेजें)
2. वीडियो भेजें, उसके कैप्शन में Instagram कैप्शन लिखें (बिना कैप्शन भेजेंगे तो बॉट पूछेगा, `/skip` से छोड़ें)
3. ✅ Done + Reel का लिंक
- `/accounts` अकाउंट देखें/हटाएँ, `/cancel` रद्द करें

## ज़रूरी बातें
- ये अनऑफिशियल Instagram API (instagrapi) इस्तेमाल करता है। Instagram इसे पसंद नहीं करता — अकाउंट पर चेकपॉइंट/ब्लॉक का खतरा रहता है।
- VPS (डेटा-सेंटर) IP से लॉगिन पर Instagram अक्सर वेरिफिकेशन माँगता है। बार-बार हो तो `.env` में भारतीय residential/mobile proxy डालें: `INSTAGRAM_PROXY=http://user:pass@host:port`
- एक अकाउंट पर दिन में बहुत सारी Reels न डालें, बीच में गैप रखें।
