"""
dayvault.sources.usb_source
~~~~~~~~~~~~~~~~~~~~~~~~~~~
Append-only USB Plug-In media source provider for macOS using Apple's
native ImageCaptureCore framework (iPhone, iPad, or PTP/USB cameras).

Zero cloud storage required: when an unlocked iPhone is plugged into the Mac
via USB, DayVault discovers new photos/videos directly from the device,
streams them one at a time through the transient staging buffer to Telegram,
verifies SHA-256 integrity, and immediately deletes the local transient copy.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import plistlib
import queue
import subprocess
import tempfile
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from dayvault.photos import compute_sha256
from dayvault.security import sanitize_filename
from dayvault.sources.base import (
    CancelCheck,
    MediaItem,
    ProgressCallback,
    SourceCancelled,
    SourceError,
)

logger = logging.getLogger("dayvault.usb")

DEFAULT_USB_BIN_DIR = Path.home() / ".dayvault" / "bin"
USB_HELPER_BINARY_NAME = "dayvault-usb-helper"
DEFAULT_CATALOG_TIMEOUT = 90
DOWNLOAD_TIMEOUT = 600
USB_TOOLCHAIN_MESSAGE = (
    "USB Plug-In needs Xcode Command Line Tools with the macOS SDK. "
    "Install them in Terminal with xcode-select --install, then try again."
)

_VIDEO_EXTENSIONS = {".mov", ".mp4", ".m4v", ".avi", ".mkv", ".3gp"}


class UsbError(SourceError):
    """Base exception for USB device operations."""


class UsbDeviceNotFoundError(UsbError):
    """Raised when no USB iPhone or camera is connected."""


class UsbDeviceLockedError(UsbError):
    """Raised when a connected iPhone is locked and requires passcode/Trust."""


class UsbTimeoutError(UsbError):
    """Raised when Image Capture or its helper stops responding."""


_USB_HELPER_SWIFT = r"""
import Foundation
import CryptoKit
import ImageCaptureCore
import UniformTypeIdentifiers

enum HelperMode {
    case list(keepOpen: Bool)
    case download(itemID: String, deviceID: String, directory: URL)
}

func digest(_ fields: [String]) -> String {
    let data = try! JSONEncoder().encode(fields)
    return SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
}

func deviceIdentifier(_ device: ICCameraDevice) -> String {
    digest([device.serialNumberString ?? device.uuidString ?? device.name ?? "USB Camera"])
}

func diagnostic(_ message: String) {
    FileHandle.standardError.write(Data("dayvault-usb-helper: \(message)\n".utf8))
}

func writeJSON(_ result: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: result),
       let output = String(data: data, encoding: .utf8) {
        print(output)
    } else {
        print("{\"ok\":false,\"error\":\"json_encode_failed\"}")
    }
    fflush(stdout)
}

func emitJSON(_ result: [String: Any]) -> Never {
    writeJSON(result)
    exit(0)
}

struct CameraMedia {
    let file: ICCameraFile
    let name: String
    let isVideo: Bool

    init?(_ file: ICCameraFile) {
        guard let name = file.name ?? file.originalFilename,
              !name.isEmpty, name != ".", name != "..",
              (name as NSString).lastPathComponent == name else { return nil }
        let type = file.uti.flatMap(UTType.init)
        let suffixType = UTType(filenameExtension: (name as NSString).pathExtension)
        isVideo = type?.conforms(to: .movie) == true || suffixType?.conforms(to: .movie) == true
        guard isVideo || type?.conforms(to: .image) == true || suffixType?.conforms(to: .image) == true
        else { return nil }
        self.file = file
        self.name = name
    }

    var legacyID: String {
        "\(name)_\(file.fileSize)_\(Int(file.creationDate?.timeIntervalSince1970 ?? 0))"
    }

    func identifier(deviceID: String) -> String {
        var folders: [String] = []
        var parent = file.parentFolder
        while let folder = parent {
            folders.append(folder.name ?? "")
            parent = folder.parentFolder
        }
        // PTP object handles can change between sessions. Use public file metadata.
        return "v2-" + digest([deviceID, legacyID] + folders.reversed())
    }
}

final class UsbHelper: NSObject, ICDeviceBrowserDelegate, ICCameraDeviceDelegate, ICCameraDeviceDownloadDelegate {
    private let browser = ICDeviceBrowser()
    private let mode: HelperMode
    private let formatter = ISO8601DateFormatter()
    private var cameras: [ICCameraDevice] = []
    private var activeDevice: ICCameraDevice?
    private var restricted = false
    private var openingSession = false
    private var catalogReady = false
    private var downloadDirectory: URL?
    private var downloadTimer: DispatchWorkItem?
    private var downloadTimeout = 600.0
    private var sessionFiles: [String: CameraMedia] = [:]
    private var serving = false
    private var closing = false
    private var enumeratedCount = 0
    private var lastProgress = ""
    private var selection: DispatchWorkItem?

    init(mode: HelperMode) {
        self.mode = mode
    }

    func run(catalogTimeout: Double, downloadTimeout: Double) {
        self.downloadTimeout = downloadTimeout
        browser.delegate = self
        let mask = ICDeviceTypeMask.camera.rawValue | ICDeviceLocationTypeMask.local.rawValue
        browser.browsedDeviceTypeMask = ICDeviceTypeMask(rawValue: mask)!
        browser.start()

        // Image Capture can miss a device on its first pass while another client closes its session.
        DispatchQueue.main.asyncAfter(deadline: .now() + min(4, catalogTimeout / 2)) {
            if self.activeDevice == nil {
                self.browser.stop()
                self.browser.start()
            }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + min(12, catalogTimeout)) {
            if self.activeDevice == nil {
                self.fail("no_device", "No matching USB iPhone or camera detected by Image Capture.")
            }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + catalogTimeout) {
            guard !self.serving, self.downloadDirectory == nil, !self.closing else { return }
            guard let camera = self.activeDevice else {
                self.fail("no_device", "No matching USB iPhone or camera detected by Image Capture.")
            }
            if self.restricted || camera.isAccessRestrictedAppleDevice {
                self.fail("locked", "Unlock your iPhone and tap Trust if prompted, then retry sync.")
            }
            self.fail(
                "timeout",
                "Timed out waiting for the USB catalog (\(camera.contentCatalogPercentCompleted)%, \(self.enumeratedCount) entries reported)."
            )
        }
        _ = Timer.scheduledTimer(withTimeInterval: 3, repeats: true) { [weak self] _ in
            self?.reportCatalogProgress()
        }
        RunLoop.main.run()
    }

    private func fail(_ code: String, _ message: String) -> Never {
        var result: [String: Any] = ["ok": false, "error": code, "message": message]
        if let camera = activeDevice {
            result["device"] = camera.name ?? "USB Camera"
        }
        emitJSON(result)
    }

    func deviceBrowser(_ browser: ICDeviceBrowser, didAdd device: ICDevice, moreComing: Bool) {
        if let camera = device as? ICCameraDevice {
            diagnostic("Discovered \(camera.name ?? "camera") (kind=\(camera.productKind ?? "unknown"), transport=\(camera.transportType ?? "unknown"), USB location=\(camera.usbLocationID)).")
            if camera.transportType == ICDeviceTransport.transportTypeUSB.rawValue {
                cameras.append(camera)
            }
        }
        if !moreComing && activeDevice == nil {
            selection?.cancel()
            let work = DispatchWorkItem { [weak self] in self?.selectDevice() }
            selection = work
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.35, execute: work)
        }
    }

    private func selectDevice() {
        guard activeDevice == nil else { return }
        let ordered = cameras.sorted {
            let lhs = $0.productKind == "iPhone" ? 0 : 1
            let rhs = $1.productKind == "iPhone" ? 0 : 1
            return (lhs, $0.usbLocationID) < (rhs, $1.usbLocationID)
        }
        let selected: ICCameraDevice?
        if case .download(_, let deviceID, _) = mode, !deviceID.isEmpty {
            selected = ordered.first { deviceIdentifier($0) == deviceID }
        } else {
            selected = ordered.first
        }
        guard let camera = selected else { return }
        activeDevice = camera
        restricted = camera.isAccessRestrictedAppleDevice
        camera.delegate = self
        openSessionIfNeeded(camera)
        reportCatalogProgress()
    }

    private func openSessionIfNeeded(_ camera: ICCameraDevice) {
        guard !openingSession, !camera.hasOpenSession else { return }
        openingSession = true
        camera.requestOpenSession()
    }

    private func reportCatalogProgress() {
        guard let camera = activeDevice, !serving, downloadDirectory == nil, !closing else { return }
        let progress: String
        if restricted || camera.isAccessRestrictedAppleDevice {
            progress = "Waiting for the iPhone to be unlocked and trusted."
        } else if camera.hasOpenSession {
            progress = "Loading catalog: \(camera.contentCatalogPercentCompleted)% (\(enumeratedCount) entries reported)."
        } else {
            progress = "Opening the Image Capture session."
        }
        if progress != lastProgress {
            diagnostic(progress)
            lastProgress = progress
        }
    }

    func deviceBrowser(_ browser: ICDeviceBrowser, didRemove device: ICDevice, moreGoing: Bool) {
        cameras.removeAll { $0 === device }
        didRemove(device)
    }

    func didRemove(_ device: ICDevice) {
        if device === activeDevice, !closing {
            fail("no_device", "USB device disconnected during sync. Reconnect it and retry.")
        }
    }

    func device(_ device: ICDevice, didOpenSessionWithError error: Error?) {
        guard let camera = activeDevice, device === camera else { return }
        openingSession = false
        if let error = error {
            let code = (error as NSError).code
            if restricted || camera.isAccessRestrictedAppleDevice || [-9943, -9951, -9953].contains(code) {
                restricted = true
                reportCatalogProgress()
                return
            }
            fail("session_error", "Could not open the USB device: \(error.localizedDescription)")
        }
        processCatalogIfReady(camera)
    }

    func device(_ device: ICDevice, didCloseSessionWithError error: Error?) {
        if closing && device === activeDevice {
            browser.stop()
            exit(0)
        }
    }

    private func closeSession() {
        guard !closing else { return }
        closing = true
        if let camera = activeDevice, camera.hasOpenSession {
            camera.requestCloseSession()
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                self.browser.stop()
                exit(0)
            }
        } else {
            browser.stop()
            exit(0)
        }
    }

    func cameraDeviceDidEnableAccessRestriction(_ device: ICDevice) {
        guard device === activeDevice else { return }
        restricted = true
        reportCatalogProgress()
    }

    func cameraDeviceDidRemoveAccessRestriction(_ device: ICDevice) {
        guard let camera = activeDevice, device === camera else { return }
        restricted = false
        openSessionIfNeeded(camera)
        processCatalogIfReady(camera)
        reportCatalogProgress()
    }

    func cameraDevice(_ camera: ICCameraDevice, didAdd items: [ICCameraItem]) {
        if camera === activeDevice { enumeratedCount += items.count }
    }

    func cameraDevice(_ camera: ICCameraDevice, didRemove items: [ICCameraItem]) {}
    func cameraDevice(_ camera: ICCameraDevice, didRenameItems items: [ICCameraItem]) {}
    func cameraDeviceDidChangeCapability(_ camera: ICCameraDevice) {}
    func cameraDevice(_ camera: ICCameraDevice, didReceiveThumbnail thumbnail: CGImage?, for item: ICCameraItem, error: Error?) {}
    func cameraDevice(_ camera: ICCameraDevice, didReceiveMetadata metadata: [AnyHashable: Any]?, for item: ICCameraItem, error: Error?) {}
    func cameraDevice(_ camera: ICCameraDevice, didReceivePTPEvent eventData: Data) {}

    func deviceDidBecomeReady(withCompleteContentCatalog camera: ICCameraDevice) {
        guard camera === activeDevice else { return }
        catalogReady = true
        processCatalogIfReady(camera)
    }

    private func processCatalogIfReady(_ camera: ICCameraDevice) {
        guard catalogReady, !restricted, !camera.isAccessRestrictedAppleDevice,
              !serving, downloadDirectory == nil, !closing else { return }
        let deviceID = deviceIdentifier(camera)
        let mediaFiles = (camera.mediaFiles ?? []).compactMap { $0 as? ICCameraFile }
        // Live Photo MOV companions can appear in the catalog and as a sidecar.
        let sidecars = mediaFiles.flatMap { ($0.sidecarFiles ?? []).compactMap { $0 as? ICCameraFile } }
        var seen = Set<String>()
        let files = (mediaFiles + sidecars).compactMap { file -> (String, CameraMedia)? in
            guard let item = CameraMedia(file) else { return nil }
            let id = item.identifier(deviceID: deviceID)
            return seen.insert(id).inserted ? (id, item) : nil
        }

        switch mode {
        case .list(let keepOpen):
            let items: [[String: Any]] = files.map { id, item in
                [
                    "id": id,
                    "legacy_id": item.legacyID,
                    "filename": item.name,
                    "size": item.file.fileSize,
                    "created": item.file.creationDate.map(formatter.string(from:)) ?? "",
                    "is_video": item.isVideo,
                ]
            }
            writeJSON(["ok": true, "device": camera.name ?? "USB Camera", "device_id": deviceID, "items": items])
            if keepOpen {
                sessionFiles = Dictionary(uniqueKeysWithValues: files)
                serving = true
                readTransferRequests()
            } else {
                closeSession()
            }
        case .download(let itemID, _, let directory):
            guard let match = files.first(where: { $0.0 == itemID })?.1 else {
                fail("not_found", "Media item no longer matches the catalog on this USB device.")
            }
            startDownload(match, to: directory, using: camera)
        }
    }

    private func readTransferRequests() {
        DispatchQueue.global(qos: .userInitiated).async {
            while let line = readLine() {
                DispatchQueue.main.async { self.handleTransferRequest(line) }
            }
            DispatchQueue.main.async { self.closeSession() }
        }
    }

    private func handleTransferRequest(_ line: String) {
        guard !closing, downloadDirectory == nil, let camera = activeDevice else { return }
        guard let request = try? JSONDecoder().decode([String: String].self, from: Data(line.utf8)),
              let id = request["id"], let path = request["out"],
              let dir = downloadDirectoryURL(path) else {
            writeJSON(["ok": false, "error": "invalid_arguments", "message": "Download requires an item ID and an existing absolute directory."])
            return
        }
        guard let item = sessionFiles[id] else {
            writeJSON(["ok": false, "error": "not_found", "message": "Media item is missing from the USB catalog."])
            return
        }
        guard !restricted, !camera.isAccessRestrictedAppleDevice else {
            writeJSON(["ok": false, "error": "locked", "message": "Unlock and trust the iPhone before retrying this USB transfer."])
            return
        }
        startDownload(item, to: dir, using: camera)
    }

    private func startDownload(_ item: CameraMedia, to directory: URL, using camera: ICCameraDevice) {
        downloadDirectory = directory
        let deadline = DispatchWorkItem { [weak self] in
            self?.fail("download_timeout", "Timed out downloading a USB media item.")
        }
        downloadTimer = deadline
        DispatchQueue.main.asyncAfter(deadline: .now() + downloadTimeout, execute: deadline)
        let options: [ICDownloadOption: Any] = [
            .downloadsDirectoryURL: directory,
            .saveAsFilename: item.name,
            .overwrite: false,
            .deleteAfterSuccessfulDownload: false,
            .sidecarFiles: false,
        ]
        camera.requestDownloadFile(
            item.file,
            options: options,
            downloadDelegate: self,
            didDownloadSelector: #selector(didDownloadFile(_:error:options:contextInfo:)),
            contextInfo: nil
        )
    }

    @objc func didDownloadFile(
        _ file: ICCameraFile,
        error: Error?,
        options: [String: Any],
        contextInfo: UnsafeMutableRawPointer?
    ) {
        guard let directory = downloadDirectory, !closing else { return }
        downloadDirectory = nil
        downloadTimer?.cancel()
        downloadTimer = nil
        if let error = error {
            if restricted || activeDevice?.isAccessRestrictedAppleDevice == true {
                completeDownload(["ok": false, "error": "locked", "message": "Unlock and trust the iPhone before retrying this USB transfer."])
            } else {
                completeDownload(["ok": false, "error": "download_error", "message": error.localizedDescription])
            }
            return
        }
        guard let savedName = options[ICDownloadOption.savedFilename.rawValue] as? String
                  ?? options[ICDownloadOption.saveAsFilename.rawValue] as? String ?? file.name,
              !savedName.isEmpty,
              (savedName as NSString).lastPathComponent == savedName,
              savedName != ".", savedName != ".." else {
            completeDownload(["ok": false, "error": "download_error", "message": "Image Capture returned an invalid download filename."])
            return
        }
        let path = directory.appendingPathComponent(savedName).path
        guard FileManager.default.fileExists(atPath: path) else {
            completeDownload(["ok": false, "error": "download_error", "message": "Image Capture reported success but the downloaded file is missing."])
            return
        }
        completeDownload(["ok": true, "path": path, "filename": savedName])
    }

    private func completeDownload(_ result: [String: Any]) {
        writeJSON(result)
        if !serving { closeSession() }
    }
}

func downloadDirectoryURL(_ path: String) -> URL? {
    guard path.hasPrefix("/") else { return nil }
    let url = URL(fileURLWithPath: path, isDirectory: true)
    return (try? url.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true ? url : nil
}

let args = Array(CommandLine.arguments.dropFirst())
let command = args.first ?? "list"
func option(_ name: String) -> String? {
    guard let index = args.firstIndex(of: name), index + 1 < args.count else { return nil }
    return args[index + 1]
}

func timeout(_ optionName: String, defaultValue: Double) -> Double {
    guard let value = option(optionName).flatMap(Double.init), value.isFinite, value > 0 else {
        return defaultValue
    }
    return value
}

let mode: HelperMode
switch command {
case "list":
    mode = .list(keepOpen: args.contains("--keep-open"))
case "download":
    guard let id = option("--id"), !id.isEmpty,
          let path = option("--out"), let directory = downloadDirectoryURL(path) else {
        emitJSON(["ok": false, "error": "invalid_arguments", "message": "Download requires --id and an existing absolute --out directory."])
    }
    mode = .download(itemID: id, deviceID: option("--device") ?? "", directory: directory)
default:
    emitJSON(["ok": false, "error": "invalid_arguments", "message": "Use list or download."])
}

let helper = UsbHelper(mode: mode)
helper.run(
    catalogTimeout: timeout("--timeout", defaultValue: 90),
    downloadTimeout: timeout("--download-timeout", defaultValue: 600)
)
"""


def _parse_iso_datetime(value: Optional[str]) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _is_video_filename(filename: str) -> bool:
    return Path(filename).suffix.lower() in _VIDEO_EXTENSIONS


def _decode_helper_response(raw: str) -> Dict[str, Any]:
    try:
        response = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise UsbError("Invalid JSON response from USB helper.") from exc
    if not isinstance(response, dict):
        raise UsbError("Invalid response from USB helper.")
    return response


class _UsbHelperSession:
    """One Image Capture catalog and download session for a coordinator run."""

    def __init__(self, binary: Path, args: List[str]):
        self._process = subprocess.Popen(
            [str(binary), *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self._replies: queue.Queue[str] = queue.Queue()
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()

    def _read_stdout(self) -> None:
        with self._process.stdout as stdout:
            for line in stdout:
                self._replies.put(line)
        self._replies.put("")

    @property
    def running(self) -> bool:
        return self._process.poll() is None

    def receive(self, timeout: int, should_cancel: Optional[CancelCheck]) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            if should_cancel and should_cancel():
                raise SourceCancelled("Cancelled during USB sync.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UsbTimeoutError("Timed out waiting for Image Capture.")
            try:
                reply = self._replies.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                continue
            if not reply:
                raise UsbError("The Image Capture session ended unexpectedly.")
            return _decode_helper_response(reply)

    def download(
        self, item_id: str, directory: Path, should_cancel: Optional[CancelCheck]
    ) -> Dict[str, Any]:
        try:
            self._process.stdin.write(json.dumps({"id": item_id, "out": str(directory)}) + "\n")
            self._process.stdin.flush()
        except BrokenPipeError:
            # A disconnect can end the session between commands with a queued device error.
            pass
        return self.receive(DOWNLOAD_TIMEOUT + 5, should_cancel)

    def close(self) -> None:
        try:
            self._process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self._process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        self._reader.join()


class UsbPhotosManager:
    """
    Discovers and streams media directly from a USB-connected iPhone or camera
    using macOS ImageCaptureCore without touching the user's device gallery.
    """

    def __init__(
        self,
        bin_dir: Optional[Path] = None,
        helper_runner: Optional[Callable[[List[str], int], Dict[str, Any]]] = None,
        timeout_seconds: int = DEFAULT_CATALOG_TIMEOUT,
    ):
        self.bin_dir = Path(bin_dir or DEFAULT_USB_BIN_DIR).expanduser().resolve()
        self.helper_binary = self.bin_dir / USB_HELPER_BINARY_NAME
        self._helper_hash_file = self.bin_dir / f"{USB_HELPER_BINARY_NAME}.sha256"
        self._helper_runner = helper_runner
        self.timeout_seconds = max(5, int(timeout_seconds))
        self._authenticated = False
        self._device_name: Optional[str] = None
        self._session: Optional[_UsbHelperSession] = None

    @property
    def is_authenticated(self) -> bool:
        return self._authenticated

    @property
    def device_name(self) -> Optional[str]:
        return self._device_name

    def _has_current_helper(self, expected_hash: str) -> bool:
        try:
            return (
                self.helper_binary.is_file()
                and os.access(self.helper_binary, os.X_OK)
                and self._helper_hash_file.read_text(encoding="utf-8").strip() == expected_hash
            )
        except (OSError, UnicodeError):
            return False

    @staticmethod
    def _swift_compiler() -> list[str]:
        # /usr/bin/swiftc can exist as an Apple shim even when no toolchain is installed.
        try:
            subprocess.run(
                ["/usr/bin/xcode-select", "-p"], capture_output=True, timeout=3, check=True
            )
            subprocess.run(
                ["/usr/bin/xcrun", "--sdk", "macosx", "--find", "swiftc"],
                capture_output=True, timeout=3, check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise UsbError(USB_TOOLCHAIN_MESSAGE) from exc
        return ["/usr/bin/xcrun", "--sdk", "macosx", "swiftc"]

    def setup_issue(self) -> Optional[str]:
        """Check USB prerequisites without compiling or opening a camera session."""
        if platform.system() != "Darwin":
            return "USB Plug-In is only supported on macOS."
        expected_hash = hashlib.sha256(_USB_HELPER_SWIFT.encode("utf-8")).hexdigest()
        if not self._has_current_helper(expected_hash):
            try:
                self._swift_compiler()
            except UsbError as exc:
                return str(exc)
        return None

    def _ensure_helper_binary(self) -> Path:
        if platform.system() != "Darwin":
            raise UsbError("USB Plug-In (ImageCaptureCore) is only supported on macOS.")
        expected_hash = hashlib.sha256(_USB_HELPER_SWIFT.encode("utf-8")).hexdigest()
        if self._has_current_helper(expected_hash):
            return self.helper_binary
        compiler = self._swift_compiler()

        self.bin_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.bin_dir, 0o700)
        except OSError:
            pass

        with tempfile.TemporaryDirectory(prefix="build-usb-", dir=self.bin_dir) as build_dir:
            src_file = Path(build_dir) / f"{USB_HELPER_BINARY_NAME}.swift"
            binary = Path(build_dir) / USB_HELPER_BINARY_NAME
            fingerprint = Path(build_dir) / self._helper_hash_file.name
            src_file.write_text(_USB_HELPER_SWIFT, encoding="utf-8")
            try:
                proc = subprocess.run(
                    [*compiler, str(src_file), "-o", str(binary), "-framework", "ImageCaptureCore"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise UsbError(f"Could not compile the USB helper: {exc}") from exc
            if proc.returncode != 0:
                raise UsbError(f"Failed to compile USB helper: {proc.stderr.strip()[:300]}")
            binary.chmod(0o700)
            fingerprint.write_text(expected_hash, encoding="utf-8")
            fingerprint.chmod(0o600)
            binary.replace(self.helper_binary)
            fingerprint.replace(self._helper_hash_file)
        return self.helper_binary

    def _invoke_helper(
        self,
        args: List[str],
        timeout: Optional[int] = None,
        should_cancel: Optional[CancelCheck] = None,
    ) -> Dict[str, Any]:
        effective_timeout = timeout or self.timeout_seconds
        if self._helper_runner is not None:
            return self._helper_runner(args, effective_timeout)

        binary = self._ensure_helper_binary()
        if should_cancel and should_cancel():
            raise SourceCancelled("Cancelled before USB transfer.")
        deadline = time.monotonic() + effective_timeout + 5
        # Leave stderr connected to the service log so catalog progress is visible as it happens.
        try:
            with subprocess.Popen([str(binary), *args], stdout=subprocess.PIPE, text=True) as proc:
                try:
                    while True:
                        if should_cancel and should_cancel():
                            raise SourceCancelled("Cancelled during USB transfer.")
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise UsbTimeoutError(f"USB helper timed out during {args[0]}.")
                        try:
                            stdout, _ = proc.communicate(
                                timeout=min(remaining, 0.25) if should_cancel else remaining
                            )
                            break
                        except subprocess.TimeoutExpired:
                            continue
                finally:
                    if proc.poll() is None:
                        proc.kill()
        except OSError as exc:
            raise UsbError(f"Could not run the USB helper: {exc}") from exc

        raw = (stdout or "").strip().splitlines()
        if not raw:
            raise UsbError(f"USB helper returned no output (exit status {proc.returncode}).")
        return _decode_helper_response(raw[-1])

    @staticmethod
    def _usb_camera_interface() -> Optional[Dict[str, Any]]:
        if platform.system() != "Darwin":
            return None
        data = subprocess.check_output(
            ["/usr/sbin/ioreg", "-a", "-r", "-c", "IOUSBHostInterface", "-d", "1"],
            timeout=2,
        )
        return min(
            (entry for entry in plistlib.loads(data) if entry.get("bInterfaceClass") == 6),
            key=lambda entry: (entry.get("USB Product Name") != "iPhone", entry.get("locationID", 0)),
            default=None,
        )

    def usb_connection_id(self) -> Optional[int]:
        """Identify the current attachment. The registry entry changes on reconnect."""
        camera = self._usb_camera_interface()
        if camera is None:
            return None
        return camera["IORegistryEntryID"]

    def probe(self) -> Dict[str, Any]:
        """Detect physically attached still-image/Picture Transfer Protocol interfaces."""
        camera = self._usb_camera_interface()
        return {
            "usb_connected": camera is not None,
            "usb_device": (camera.get("USB Product Name") or "USB Camera") if camera else None,
        }

    def _raise_for_helper_error(self, payload: Dict[str, Any]) -> None:
        code = str(payload.get("error") or "")
        msg = str(payload.get("message") or "USB device error.")
        self._authenticated = False
        self._device_name = payload.get("device") or None
        if code == "no_device":
            raise UsbDeviceNotFoundError(msg)
        if code == "locked":
            raise UsbDeviceLockedError(msg)
        if code in ("timeout", "download_timeout"):
            raise UsbTimeoutError(msg)
        raise UsbError(msg)

    def _list_catalog(
        self, should_cancel: Optional[CancelCheck] = None, keep_open: bool = False
    ) -> Dict[str, Any]:
        self.close()
        args = ["list", "--timeout", str(self.timeout_seconds)]
        if should_cancel and should_cancel():
            raise SourceCancelled("Cancelled before loading the USB catalog.")
        if keep_open and self._helper_runner is None:
            self._session = _UsbHelperSession(self._ensure_helper_binary(), [*args, "--keep-open"])
            try:
                payload = self._session.receive(self.timeout_seconds + 5, should_cancel)
            except BaseException:
                self.close()
                raise
        else:
            payload = self._invoke_helper(args, should_cancel=should_cancel)
        if not payload.get("ok"):
            self.close()
            self._raise_for_helper_error(payload)
        self._authenticated = True
        self._device_name = str(payload.get("device") or "USB Device")
        return payload

    def authenticate(self, interactive: bool = False) -> bool:
        del interactive
        self._list_catalog()
        return True

    def discover_media(
        self,
        media_type: str = "all",
        limit: Optional[int] = None,
        known_ids: Optional[Set[str]] = None,
        should_cancel: Optional[CancelCheck] = None,
        keep_open: bool = False,
    ) -> List[MediaItem]:
        payload = self._list_catalog(should_cancel, keep_open)
        raw_items = [entry for entry in payload.get("items") or [] if isinstance(entry, dict)]
        legacy_counts = Counter(entry.get("legacy_id") for entry in raw_items)
        known_ids = known_ids or set()

        discovered: List[MediaItem] = []
        for entry in raw_items:
            item_id = str(entry.get("id") or "").strip()
            if not item_id:
                continue
            legacy_id = entry.get("legacy_id")
            if item_id in known_ids or f"usb:{item_id}" in known_ids:
                continue
            if legacy_id and legacy_counts[legacy_id] == 1 and (
                legacy_id in known_ids or f"usb:{legacy_id}" in known_ids
            ):
                continue

            filename = sanitize_filename(str(entry.get("filename") or f"{item_id}.bin"))
            is_video = bool(entry.get("is_video")) or _is_video_filename(filename)
            if media_type == "photos" and is_video:
                continue
            if media_type == "videos" and not is_video:
                continue

            size = int(entry.get("size") or 0)
            created = _parse_iso_datetime(entry.get("created"))
            asset = {**entry, "device_id": payload.get("device_id")}
            media_item = MediaItem(
                id=f"usb:{item_id}",
                filename=filename,
                size=max(0, size),
                created=created,
                item_type="movie" if is_video else "image",
                is_video=is_video,
                asset=asset,
                source_provider="usb",
                source_item_id=item_id,
            )
            setattr(media_item, "_stream_fn", self.stream_item_to_file)
            discovered.append(media_item)

        discovered.sort(
            key=lambda it: it.created or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        if limit is not None and limit > 0:
            discovered = discovered[:limit]
        return discovered

    def discover_new_media(
        self,
        tracker: Any,
        media_type: str = "all",
        limit: Optional[int] = None,
        should_cancel: Optional[CancelCheck] = None,
        keep_open: bool = False,
    ) -> List[MediaItem]:
        known_ids: Set[str] = set()
        if tracker is not None and hasattr(tracker, "get_successful_uuids"):
            try:
                known_ids = set(tracker.get_successful_uuids(source_provider="usb"))
            except Exception:
                known_ids = set()
        return self.discover_media(
            media_type=media_type, limit=limit, known_ids=known_ids,
            should_cancel=should_cancel, keep_open=keep_open,
        )

    def stream_item_to_file(
        self,
        item: Any,
        dest_path: Path,
        chunk_size: int = 1024 * 1024,
        progress_callback: Optional[ProgressCallback] = None,
        should_cancel: Optional[CancelCheck] = None,
    ) -> str:
        del chunk_size
        if should_cancel and should_cancel():
            raise SourceCancelled("Cancelled before USB transfer.")

        source_item_id = getattr(item, "source_item_id", None) or str(getattr(item, "id", "")).removeprefix("usb:")
        if not source_item_id:
            raise UsbError("Missing USB item identifier.")

        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="dayvault_usb_", dir=dest.parent) as scratch:
            temp_dir = Path(scratch).resolve()
            if progress_callback:
                try:
                    progress_callback({"downloaded_bytes": 0, "total_bytes": int(getattr(item, "size", 0) or 0)})
                except Exception:
                    pass

            args = [
                "download", "--id", source_item_id, "--out", str(temp_dir),
                "--timeout", str(self.timeout_seconds), "--download-timeout", str(DOWNLOAD_TIMEOUT),
            ]
            asset = getattr(item, "asset", None)
            if isinstance(asset, dict) and asset.get("device_id"):
                args.extend(["--device", asset["device_id"]])
            if self._session is not None:
                try:
                    payload = self._session.download(source_item_id, temp_dir, should_cancel)
                except BaseException:
                    self.close()
                    raise
                if not self._session.running:
                    self.close()
            else:
                payload = self._invoke_helper(
                    args, timeout=self.timeout_seconds + DOWNLOAD_TIMEOUT, should_cancel=should_cancel
                )
            if should_cancel and should_cancel():
                raise SourceCancelled("Cancelled during USB transfer.")
            if not payload.get("ok"):
                self._raise_for_helper_error(payload)

            downloaded = Path(str(payload.get("path") or ""))
            if (
                downloaded.parent != temp_dir
                or downloaded.is_symlink()
                or not downloaded.is_file()
                or downloaded.stat().st_size == 0
            ):
                raise UsbError("USB download did not produce a valid file in its staging directory.")
            downloaded.chmod(0o600)
            sha256 = compute_sha256(downloaded)
            if should_cancel and should_cancel():
                raise SourceCancelled("Cancelled during USB transfer.")
            downloaded.replace(dest)

            if progress_callback:
                try:
                    final_size = dest.stat().st_size
                    progress_callback({"downloaded_bytes": final_size, "total_bytes": final_size})
                except Exception:
                    pass

            return sha256

    def close(self) -> None:
        session, self._session = self._session, None
        if session is not None:
            session.close()
        self._authenticated = False
        self._device_name = None


class UsbSource:
    """Append-only USB Plug-In provider implementing ``MediaSourceProvider``."""

    source_name = "usb"

    def __init__(self, manager: Optional[UsbPhotosManager] = None):
        self.manager = manager or UsbPhotosManager()

    @property
    def is_authenticated(self) -> bool:
        return self.manager.is_authenticated

    def authenticate(self, interactive: bool = False) -> bool:
        return self.manager.authenticate(interactive=interactive)

    def discover_media(
        self, media_type: str = "all", limit: Optional[int] = None
    ) -> List[MediaItem]:
        return self.manager.discover_media(media_type=media_type, limit=limit)

    def discover_new_media(
        self,
        tracker: Any,
        media_type: str = "all",
        limit: Optional[int] = None,
    ) -> List[MediaItem]:
        return self.manager.discover_new_media(
            tracker=tracker, media_type=media_type, limit=limit
        )

    def stream_to_file(
        self,
        item: Any,
        dest_path: Path,
        chunk_size: int = 1024 * 1024,
        progress_callback: Optional[ProgressCallback] = None,
        should_cancel: Optional[CancelCheck] = None,
    ) -> str:
        return self.manager.stream_item_to_file(
            item,
            dest_path,
            chunk_size=chunk_size,
            progress_callback=progress_callback,
            should_cancel=should_cancel,
        )

    def close(self) -> None:
        self.manager.close()
