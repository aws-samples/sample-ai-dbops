// 빌드 결과는 console/server.py 가 같은 출처(127.0.0.1)에서 제공한다. 외부 CDN·폰트 없음
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  base: "/",
  // 폰트·이미지를 data: URI 로 넣지 않는다 (CSP font-src/img-src 를 'self' 로 유지)
  build: { outDir: "dist", emptyOutDir: true, sourcemap: false, chunkSizeWarningLimit: 4000, assetsInlineLimit: 0 },
});
