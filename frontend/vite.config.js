import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev server proxies API calls to the FastAPI backend on :8000.
// In production the built files are served by FastAPI from frontend/dist.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/health": "http://127.0.0.1:8000",
      "/heartbeat": "http://127.0.0.1:8000",
      "/news": "http://127.0.0.1:8000",
      "/state": "http://127.0.0.1:8000",
      "/events": "http://127.0.0.1:8000",
      "/decision": "http://127.0.0.1:8000",
    },
  },
});
