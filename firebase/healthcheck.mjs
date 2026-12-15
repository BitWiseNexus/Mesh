// Docker health check of the emulator container: Auth, Firestore and Storage all answer.
// (The hub alone isn't enough — it comes up first.)
const urls = ["http://127.0.0.1:9099/", "http://127.0.0.1:8080/", "http://127.0.0.1:9199/"];

try {
  // Any answer will do: an emulator that isn't up refuses the connection.
  await Promise.all(urls.map((url) => fetch(url, { signal: AbortSignal.timeout(3000) })));
  process.exit(0);
} catch {
  process.exit(1);
}
