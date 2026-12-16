# WeatherGPT v2 - how to run
1. py -3.13 -m pip install -r requirements.txt
2. (optional, for Hindi/Kannada and smarter replies) set a free Gemini key from https://aistudio.google.com :
   Windows PowerShell:  $env:GEMINI_API_KEY="your_key"
3. py -3.13 -m uvicorn backend:app --reload
4. Open http://127.0.0.1:8000 in Chrome

Features: live weather, 7-day cards, rain timing ("when will it rain"), Yes/No answers, alerts + safety steps,
regions (South India...), compare cities, typo correction + "did you mean", my-location button,
Land/Water/Air profession modes, health tips, saved places, weather diary, WhatsApp sharing, voice in/out.
