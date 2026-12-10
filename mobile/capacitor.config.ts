import type { CapacitorConfig } from '@capacitor/cli';
import { writeFileSync } from 'fs';
import { join } from 'path';

// One config, two variants. CLASSUP_ENV=production switches host + app id.
// Staging is the default so a local build can never point at real schools by accident.
const env = process.env.CLASSUP_ENV === 'production' ? 'production' : 'staging';

const HOSTS = {
  staging: 'https://classup-staging.up.railway.app',
  production: 'https://app.classup.co.za',
} as const;

// The bundled pages (offline / error screen, placeholder index) need the
// server address to send the person back. cap sync reads this config, so
// write it next to them here: one source for the host.
writeFileSync(
  join(__dirname, 'www', 'server.js'),
  `window.CLASSUP_SERVER = ${JSON.stringify(HOSTS[env])};\n`,
);

const config: CapacitorConfig = {
  appId: env === 'production' ? 'za.co.classup.app' : 'za.co.classup.app.staging',
  appName: env === 'production' ? 'ClassUp' : 'ClassUp Staging',
  // Bundled content is only the offline/error page; every real screen comes from the server.
  webDir: 'www',
  server: {
    url: HOSTS[env], // the bridge origin is the only content origin
    cleartext: false,
    // allowNavigation intentionally empty: other sites open outside the main web view.
    errorPath: 'offline.html',
  },
  ios: {
    limitsNavigationsToAppBoundDomains: true,
    contentInset: 'never',
  },
  android: {
    useLegacyBridge: false, // keep the origin-checked bridge
    webContentsDebuggingEnabled: env !== 'production',
  },
  plugins: {
    CapacitorHttp: { enabled: false },
    CapacitorCookies: { enabled: false },
    SplashScreen: {
      launchShowDuration: 0,
      launchAutoHide: true,
      backgroundColor: '#1B3A6B',
    },
    // Show pushes that arrive while the app is open, too.
    PushNotifications: {
      presentationOptions: ['badge', 'sound', 'alert'],
    },
  },
};

export default config;
