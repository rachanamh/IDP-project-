# WeatherGPT - how to run

1. Install Python 3.10+ and open this folder in VS Code terminal.
2. pip install -r requirements.txt
3. (Optional, for the AI replies and Hindi/Kannada) get a free key at https://aistudio.google.com
   - Windows:  set GEMINI_API_KEY=your_key
   - Mac/Linux: export GEMINI_API_KEY=your_key
   Without a key it still works, with simple English replies.
4. uvicorn backend:app --reload
5. Open http://127.0.0.1:8000

Try: "Will it rain tomorrow in Mysuru?", "How were the waves in Mangalore?" (choose Fisherman),
"Should I irrigate in Mandya?" (choose Farmer), "Weather in Delhi same day last year".
Right-click a saved place to delete it.

Files: backend.py (FastAPI + Open-Meteo + Gemini + SQLite), frontend/index.html (chat UI, voice).
