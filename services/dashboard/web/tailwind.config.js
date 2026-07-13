/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{js,ts,jsx,tsx}"],
  theme: {
    extend: {
      colors: {
        // dense trading-desk palette — dark, high-contrast, not the light
        // office-app default Wissehr's own theme uses
        panel: "#12161c",
        "panel-alt": "#171c24",
        border: "#232a35",
        positive: "#22c55e",
        negative: "#ef4444",
      },
    },
  },
  plugins: [],
};
