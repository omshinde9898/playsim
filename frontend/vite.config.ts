import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 3000,
    proxy: {
      "/workflow": {
        target: "http://backend:8000",
        changeOrigin: true,
      },
      "/vnc": {
        target: "http://backend:6080",
        changeOrigin: true,
        ws: true,
      },
    },
  },
});
