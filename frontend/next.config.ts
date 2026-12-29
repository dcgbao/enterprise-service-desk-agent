import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  output: "standalone",
  async rewrites() {
    const configuredOrigin = process.env.API_ORIGIN ?? "http://127.0.0.1:8000";
    if (configuredOrigin === "") {
      return [];
    }

    const origin = URL.parse(configuredOrigin);
    if (
      !origin ||
      !["http:", "https:"].includes(origin.protocol) ||
      origin.username ||
      origin.password ||
      origin.pathname !== "/" ||
      origin.search ||
      origin.hash
    ) {
      throw new Error("Set API_ORIGIN to an HTTP(S) origin without credentials, path, query or fragment.");
    }

    return [
      {
        source: "/api/:path*",
        destination: `${origin.origin}/api/:path*`,
      },
    ];
  },
};

export default nextConfig;
