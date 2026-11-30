import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// In development the app runs on :5173 and forwards /api to the FastAPI backend.
// API_TARGET overrides where the backend is (default http://localhost:8000).
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { "/api": process.env.API_TARGET || "http://localhost:8000" },
  },
});
