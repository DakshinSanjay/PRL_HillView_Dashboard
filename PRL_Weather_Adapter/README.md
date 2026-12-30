# PRL Weather & Sky Local Adapter

Lightweight local adapter (`127.0.0.1:8002`) so `PRL_HillView_Dashboard` stays clean and doesn't need per-API custom plumbing. Reuses the dashboard's existing `venv` (`fastapi`, `uvicorn`, `httpx`).

## Setup on the Pi

1. Edit `config.json` and replace `<weather-station-ip>` with your weather station Pi's IP or hostname:
   ```json
   "weather_base_url": "http://192.168.x.x:8000"
   ```
2. Make `start.sh` executable and start the service:
   ```bash
   chmod +x /home/pi/PRL_HillView_Dashboard/PRL_Weather_Adapter/start.sh
   sudo cp /home/pi/PRL_HillView_Dashboard/PRL_Weather_Adapter/weather-adapter.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable weather-adapter.service
   sudo systemctl start weather-adapter.service
   ```
3. Verify:
   ```bash
   curl http://127.0.0.1:8002/api/weather
   curl -I http://127.0.0.1:8002/api/sky
   ```

## Connect in `/admin/blocks`
- **Content Type:** `API URL (JSON / Weather / News)`
- **API / Stream URL:** `http://127.0.0.1:8002/api/weather`
- *(Optional)* **Advanced API & Optional Camera Options → Camera Stream URL:** `http://127.0.0.1:8002/api/sky` (or use a standalone `Camera Stream` block with `http://127.0.0.1:8002/api/sky`).
