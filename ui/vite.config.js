import { defineConfig } from "vite";

// Relative asset paths let the same build run at "/" locally/in Docker and
// under a reverse-proxy prefix such as /auditlens/ on Vercel.
export default defineConfig({
  base: "./",
});
