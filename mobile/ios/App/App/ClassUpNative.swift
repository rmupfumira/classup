import Foundation
import Capacitor
import CryptoKit
import Security
import UIKit
import WebKit

// ClassUpNative: the iPhone app holds its own sign-in
// (docs/mobile-architecture-assessment.md §4).
//
// * A P-256 key made in the Secure Enclave identifies this install
//   ("installation"); every auth call is signed with it, so a copied
//   refresh token is useless on another phone.
// * The refresh token lives in the Keychain (this device only), never in
//   the web view. The web view only ever gets a 60-minute access cookie,
//   through a one-time code the page exchanges (/auth/app-session/exchange).
// * So closing the app, iOS dropping web view cookies, or opening the app
//   from a notification never asks for the password again.
//
// JS side: app/static/js/native.js (ClassUpApp).

@objc(ClassUpNativePlugin)
public class ClassUpNativePlugin: CAPPlugin, CAPBridgedPlugin {
    public let identifier = "ClassUpNativePlugin"
    public let jsName = "ClassUpNative"
    public let pluginMethods: [CAPPluginMethod] = [
        CAPPluginMethod(name: "status", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "login", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "loginMfa", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "renewSession", returnType: CAPPluginReturnPromise),
        CAPPluginMethod(name: "logout", returnType: CAPPluginReturnPromise),
    ]

    private lazy var session: AppSession = {
        let base = bridge?.config.serverURL ?? URL(string: "https://classup-staging.up.railway.app")!
        return AppSession(serverURL: base)
    }()

    override public func load() {
        _ = session
    }

    @objc func status(_ call: CAPPluginCall) {
        call.resolve(["signedIn": AppSession.hasRefreshToken])
    }

    @objc func login(_ call: CAPPluginCall) {
        var body: [String: Any] = [
            "email": call.getString("email") ?? "",
            "password": call.getString("password") ?? "",
            "remember_me": call.getBool("remember") ?? false,
        ]
        if let slug = call.getString("tenant_slug"), !slug.isEmpty { body["tenant_slug"] = slug }
        run(call) { try await self.session.login(path: "/api/v1/auth/login", body: body) }
    }

    @objc func loginMfa(_ call: CAPPluginCall) {
        let body: [String: Any] = [
            "mfa_token": call.getString("mfa_token") ?? "",
            "code": call.getString("code") ?? "",
        ]
        run(call) { try await self.session.login(path: "/api/v1/auth/login/mfa", body: body) }
    }

    @objc func renewSession(_ call: CAPPluginCall) {
        run(call) { ["code": try await self.session.exchangeCode()] }
    }

    @objc func logout(_ call: CAPPluginCall) {
        run(call) {
            await self.session.logout()
            await AppSession.clearWebViewCookies()
            return [:]
        }
    }

    private func run(_ call: CAPPluginCall, _ work: @escaping () async throws -> [String: Any]) {
        Task {
            do {
                call.resolve(try await work())
            } catch let err as NativeError {
                call.reject(err.message, err.code)
            } catch {
                call.reject("Something went wrong. Please try again.", "NETWORK", error)
            }
        }
    }
}

// MARK: - Errors

enum NativeError: Error {
    case unavailable            // the server has app sign-in switched off
    case signedOut              // no session, or the server ended it
    case server(String)         // a message from the server, safe to show
    case network                // offline / timeout: try again later

    var code: String {
        switch self {
        case .unavailable: return "UNAVAILABLE"
        case .signedOut: return "SIGNED_OUT"
        case .server: return "SERVER"
        case .network: return "NETWORK"
        }
    }

    var message: String {
        switch self {
        case .unavailable: return "App sign-in isn't available."
        case .signedOut: return "Please sign in again."
        case .server(let m): return m
        case .network: return "No connection. Check your internet and try again."
        }
    }
}

// MARK: - Session

actor AppSession {
    private let origin: String
    private let http: URLSession
    private var accessToken: String?
    private var accessExpiry = Date.distantPast

    init(serverURL: URL) {
        var parts = URLComponents()
        parts.scheme = serverURL.scheme
        parts.host = serverURL.host
        parts.port = serverURL.port
        origin = parts.url?.absoluteString ?? serverURL.absoluteString
        let config = URLSessionConfiguration.ephemeral   // no cookies of its own
        config.httpCookieAcceptPolicy = .never
        config.httpShouldSetCookies = false
        config.timeoutIntervalForRequest = 20
        http = URLSession(configuration: config)
    }

    static var hasRefreshToken: Bool { Keychain.get(Keychain.refresh) != nil }

    // Sign in (password or MFA step). Returns what the page needs next.
    func login(path: String, body: [String: Any]) async throws -> [String: Any] {
        var (status, json) = try await signed("POST", path, body: body)
        if status == 401, Self.isBadSignature(json) {
            // The server no longer knows this install (e.g. after a database
            // reset): register a fresh one and try once more.
            resetInstallation()
            (status, json) = try await signed("POST", path, body: body)
        }
        if status == 300 {
            return ["status": "choose_tenant", "tenants": json["tenants"] ?? [Any]()]
        }
        if status == 200, (json["status"] as? String) == "mfa_required" {
            return ["status": "mfa_required", "mfa_token": (json["mfa_token"] as? String) ?? ""]
        }
        guard status == 200, let data = json["data"] as? [String: Any] else {
            throw Self.serverError(status, json)
        }
        store(data)
        return ["status": "ok", "code": try await exchangeCode()]
    }

    // A one-time code the page swaps for a fresh access cookie.
    func exchangeCode() async throws -> String {
        guard Keychain.get(Keychain.refresh) != nil else { throw NativeError.signedOut }
        if accessToken == nil || accessExpiry < Date().addingTimeInterval(120) {
            try await refresh()
        }
        var (status, json) = try await signed("POST", "/api/v1/auth/app-session/code", body: nil, bearer: accessToken)
        if status == 401 {
            // Access token stale (password changed elsewhere, etc.): one refresh, one retry.
            try await refresh()
            (status, json) = try await signed("POST", "/api/v1/auth/app-session/code", body: nil, bearer: accessToken)
        }
        if status == 401 { wipeTokens(); throw NativeError.signedOut }
        guard status == 200, let data = json["data"] as? [String: Any], let code = data["code"] as? String else {
            throw Self.serverError(status, json)
        }
        return code
    }

    func logout() async {
        if let refreshToken = Keychain.get(Keychain.refresh) {
            _ = try? await signed("POST", "/api/v1/auth/logout",
                                  body: ["refresh_token": refreshToken], bearer: accessToken)
        }
        wipeTokens()
    }

    // MARK: private

    private func refresh() async throws {
        guard let refreshToken = Keychain.get(Keychain.refresh) else { throw NativeError.signedOut }
        let (status, json) = try await signed("POST", "/api/v1/auth/refresh", body: ["refresh_token": refreshToken])
        if status == 401 || status == 403 { wipeTokens(); throw NativeError.signedOut }
        guard status == 200, let data = json["data"] as? [String: Any] else {
            throw Self.serverError(status, json)
        }
        store(data)
    }

    private func store(_ data: [String: Any]) {
        if let refresh = data["refresh_token"] as? String { Keychain.set(Keychain.refresh, refresh) }
        accessToken = data["access_token"] as? String
        let lifetime = (data["expires_in"] as? Double) ?? 3600
        accessExpiry = Date().addingTimeInterval(lifetime)
    }

    private func wipeTokens() {
        Keychain.set(Keychain.refresh, nil)
        accessToken = nil
        accessExpiry = .distantPast
    }

    private func resetInstallation() {
        Keychain.set(Keychain.installation, nil)
        DeviceKey.delete()
    }

    private func installation() async throws -> (String, SecKey) {
        if let iid = Keychain.get(Keychain.installation), let key = DeviceKey.load() {
            return (iid, key)
        }
        let key = try DeviceKey.create()
        guard let spki = DeviceKey.publicKeySPKI(key) else { throw NativeError.server("This phone couldn't create a secure key.") }
        let device = await MainActor.run { UIDevice.current.systemVersion }
        let version = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? ""
        let body: [String: Any] = ["platform": "IOS", "public_key": spki, "app_version": version, "os_version": device]
        let (status, json) = try await send("POST", "/api/v1/app/installations", body: body, headers: [:])
        if status == 404 { DeviceKey.delete(); throw NativeError.unavailable }
        guard status == 201, let data = json["data"] as? [String: Any], let iid = data["installation_id"] as? String else {
            DeviceKey.delete()
            throw Self.serverError(status, json)
        }
        Keychain.set(Keychain.installation, iid)
        return (iid, key)
    }

    // A request signed with this install's key (mobile_session_service.signing_message).
    private func signed(_ method: String, _ path: String, body: [String: Any]?, bearer: String? = nil) async throws -> (Int, [String: Any]) {
        let (iid, key) = try await installation()
        let bodyData = try body.map { try JSONSerialization.data(withJSONObject: $0) } ?? Data()
        let timestamp = String(Int(Date().timeIntervalSince1970))
        var nonceBytes = [UInt8](repeating: 0, count: 16)
        _ = SecRandomCopyBytes(kSecRandomDefault, nonceBytes.count, &nonceBytes)
        let nonce = nonceBytes.map { String(format: "%02x", $0) }.joined()
        let bodyHash = SHA256.hash(data: bodyData).map { String(format: "%02x", $0) }.joined()
        let message = [iid, timestamp, nonce, method.uppercased(), path, bodyHash].joined(separator: "\n")
        let signature = try DeviceKey.sign(key, Data(message.utf8))
        var headers = [
            "X-ClassUp-Installation": iid,
            "X-ClassUp-Timestamp": timestamp,
            "X-ClassUp-Nonce": nonce,
            "X-ClassUp-Signature": signature.base64EncodedString(),
        ]
        if let bearer { headers["Authorization"] = "Bearer \(bearer)" }
        return try await send(method, path, bodyData: bodyData, headers: headers)
    }

    private func send(_ method: String, _ path: String, body: [String: Any], headers: [String: String]) async throws -> (Int, [String: Any]) {
        try await send(method, path, bodyData: try JSONSerialization.data(withJSONObject: body), headers: headers)
    }

    private func send(_ method: String, _ path: String, bodyData: Data, headers: [String: String]) async throws -> (Int, [String: Any]) {
        guard let url = URL(string: origin + path) else { throw NativeError.network }
        var req = URLRequest(url: url)
        req.httpMethod = method
        req.httpBody = bodyData
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        for (k, v) in headers { req.setValue(v, forHTTPHeaderField: k) }
        do {
            let (data, resp) = try await http.data(for: req)
            let status = (resp as? HTTPURLResponse)?.statusCode ?? 0
            let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
            return (status, json)
        } catch {
            throw NativeError.network
        }
    }

    private static func isBadSignature(_ json: [String: Any]) -> Bool {
        ((json["message"] as? String) ?? "").contains("couldn't be verified")
    }

    private static func serverError(_ status: Int, _ json: [String: Any]) -> NativeError {
        if status == 404 { return .unavailable }
        if status >= 500 || status == 0 { return .network }
        if let message = json["message"] as? String, !message.isEmpty { return .server(message) }
        if let detail = json["detail"] as? String, !detail.isEmpty { return .server(detail) }
        return .server("Sign-in failed. Please try again.")
    }

    // Sign-out: the web view keeps nothing of the session. IndexedDB (the
    // offline attendance queue) and local storage are left alone.
    static func clearWebViewCookies() async {
        await withCheckedContinuation { (done: CheckedContinuation<Void, Never>) in
            DispatchQueue.main.async {
                WKWebsiteDataStore.default().removeData(
                    ofTypes: [WKWebsiteDataTypeCookies, WKWebsiteDataTypeSessionStorage],
                    modifiedSince: .distantPast
                ) { done.resume() }
            }
        }
    }
}

// MARK: - Keychain (this device only, readable after first unlock)

enum Keychain {
    static let service = "za.co.classup.app.session"
    static let refresh = "refresh_token"
    static let installation = "installation_id"

    static func get(_ account: String) -> String? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var out: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &out) == errSecSuccess, let data = out as? Data else { return nil }
        return String(data: data, encoding: .utf8)
    }

    static func set(_ account: String, _ value: String?) {
        let base: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        SecItemDelete(base as CFDictionary)
        guard let value else { return }
        var add = base
        add[kSecValueData as String] = Data(value.utf8)
        add[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        SecItemAdd(add as CFDictionary, nil)
    }
}

// MARK: - Device key (Secure Enclave; software key only where there is none, e.g. the simulator)

enum DeviceKey {
    static let tag = Data("za.co.classup.app.devicekey".utf8)

    static func load() -> SecKey? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassKey,
            kSecAttrApplicationTag as String: tag,
            kSecAttrKeyType as String: kSecAttrKeyTypeECSECPrimeRandom,
            kSecReturnRef as String: true,
        ]
        var out: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &out) == errSecSuccess, let ref = out else { return nil }
        return (ref as! SecKey)
    }

    static func delete() {
        let query: [String: Any] = [kSecClass as String: kSecClassKey, kSecAttrApplicationTag as String: tag]
        SecItemDelete(query as CFDictionary)
    }

    static func create() throws -> SecKey {
        delete()
        if let key = make(secureEnclave: true) ?? make(secureEnclave: false) { return key }
        throw NativeError.server("This phone couldn't create a secure key.")
    }

    private static func make(secureEnclave: Bool) -> SecKey? {
        var priv: [String: Any] = [kSecAttrIsPermanent as String: true, kSecAttrApplicationTag as String: tag]
        var attrs: [String: Any] = [
            kSecAttrKeyType as String: kSecAttrKeyTypeECSECPrimeRandom,
            kSecAttrKeySizeInBits as String: 256,
        ]
        if secureEnclave {
            guard let access = SecAccessControlCreateWithFlags(
                nil, kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly, .privateKeyUsage, nil
            ) else { return nil }
            priv[kSecAttrAccessControl as String] = access
            attrs[kSecAttrTokenID as String] = kSecAttrTokenIDSecureEnclave
        } else {
            priv[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        }
        attrs[kSecPrivateKeyAttrs as String] = priv
        var error: Unmanaged<CFError>?
        return SecKeyCreateRandomKey(attrs as CFDictionary, &error)
    }

    // X9.63 point (04||X||Y) wrapped in the fixed P-256 SubjectPublicKeyInfo header.
    static func publicKeySPKI(_ key: SecKey) -> String? {
        guard let pub = SecKeyCopyPublicKey(key),
              let raw = SecKeyCopyExternalRepresentation(pub, nil) as Data?, raw.count == 65 else { return nil }
        let header: [UInt8] = [
            0x30, 0x59, 0x30, 0x13, 0x06, 0x07, 0x2a, 0x86, 0x48, 0xce, 0x3d, 0x02, 0x01,
            0x06, 0x08, 0x2a, 0x86, 0x48, 0xce, 0x3d, 0x03, 0x01, 0x07, 0x03, 0x42, 0x00,
        ]
        return (Data(header) + raw).base64EncodedString()
    }

    // DER-encoded ECDSA over SHA-256, what the server verifies.
    static func sign(_ key: SecKey, _ message: Data) throws -> Data {
        var error: Unmanaged<CFError>?
        guard let sig = SecKeyCreateSignature(key, .ecdsaSignatureMessageX962SHA256, message as CFData, &error) as Data? else {
            throw NativeError.server("This phone couldn't sign in securely.")
        }
        return sig
    }
}

// MARK: - Bridge view controller that registers the plugin

class ClassUpBridgeViewController: CAPBridgeViewController {
    override func capacitorDidLoad() {
        bridge?.registerPluginInstance(ClassUpNativePlugin())
    }
}
