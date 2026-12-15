import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // The Docker image (frontend/Dockerfile) asks for a self-contained server: `.next/standalone`.
  output: process.env.NEXT_OUTPUT === "standalone" ? "standalone" : undefined,
  cacheComponents: true,
  async redirects() {
    // The pre-dashboard editor lived at /canvas.
    return [{ source: "/canvas", destination: "/flows", permanent: false }];
  },
  partialPrefetching: true,
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;
