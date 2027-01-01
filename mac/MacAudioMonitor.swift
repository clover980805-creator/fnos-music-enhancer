import Foundation
import CoreAudio
import AudioToolbox

final class MacAudioMonitor {
    struct OutputDevice {
        let id: AudioDeviceID
        let uid: String
        let name: String
        let transport: String
        let isBuiltIn: Bool
        let volume: Int?
        let isMuted: Bool?
        let canSetVolume: Bool

        func toDict(isDefault: Bool) -> [String: Any] {
            var dict: [String: Any] = [
                "id": Int(id),
                "uid": uid,
                "name": name,
                "transport": transport,
                "isBuiltIn": isBuiltIn,
                "isDefault": isDefault,
                "canSetVolume": canSetVolume
            ]
            if let v = volume { dict["volume"] = v } else { dict["volume"] = NSNull() }
            if let m = isMuted { dict["isMuted"] = m } else { dict["isMuted"] = NSNull() }
            return dict
        }
    }

    var onChange: (([String: Any]) -> Void)?

    private var listenerQueue = DispatchQueue(label: "com.feiniumusic.coreaudio")
    private var observedDeviceID: AudioDeviceID = kAudioObjectUnknown
    private var defaultDeviceListenerBlock: AudioObjectPropertyListenerBlock?
    private var devicesListenerBlock: AudioObjectPropertyListenerBlock?
    private var volumeListenerBlock: AudioObjectPropertyListenerBlock?
    private var muteListenerBlock: AudioObjectPropertyListenerBlock?

    init() {
        installSystemListeners()
        observeCurrentDefaultDevice()
    }

    deinit {
        removeDeviceListeners(for: observedDeviceID)
        removeSystemListeners()
    }

    func snapshot() -> [String: Any] {
        let defID = Self.defaultOutputDeviceID()
        let allIDs = Self.allOutputDeviceIDs()
        var outputs: [[String: Any]] = []
        var defaultDict: [String: Any]? = nil

        for devID in allIDs {
            guard let info = Self.deviceInfo(for: devID) else { continue }
            let isDef = (devID == defID)
            let d = info.toDict(isDefault: isDef)
            outputs.append(d)
            if isDef { defaultDict = d }
        }

        if defaultDict == nil, defID != kAudioObjectUnknown, let info = Self.deviceInfo(for: defID) {
            defaultDict = info.toDict(isDefault: true)
        }

        var payload: [String: Any] = [
            "ok": true,
            "outputs": outputs
        ]
        payload["defaultOutput"] = defaultDict ?? NSNull()
        return payload
    }

    @discardableResult
    func setDefaultOutputVolume(_ percent: Int, expectedUID: String? = nil) -> Bool {
        let devID = Self.defaultOutputDeviceID()
        guard devID != kAudioObjectUnknown else { return false }
        if let uid = expectedUID, Self.deviceUID(for: devID) != uid { return false }
        let clamped = max(0, min(100, percent))
        var scalar = Float32(clamped) / 100.0
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioHardwareServiceDeviceProperty_VirtualMainVolume,
            mScope: kAudioDevicePropertyScopeOutput,
            mElement: kAudioObjectPropertyElementMain
        )
        guard AudioObjectHasProperty(devID, &address) else { return false }
        var isSettable: DarwinBoolean = false
        guard AudioObjectIsPropertySettable(devID, &address, &isSettable) == noErr, isSettable.boolValue else {
            return false
        }
        let status = AudioObjectSetPropertyData(
            devID,
            &address,
            0,
            nil,
            UInt32(MemoryLayout<Float32>.size),
            &scalar
        )
        if status == noErr && clamped > 0 {
            // Unmute if raising volume from muted state
            var muteVal: UInt32 = 0
            var muteAddr = AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyMute,
                mScope: kAudioDevicePropertyScopeOutput,
                mElement: kAudioObjectPropertyElementMain
            )
            var muteSettable: DarwinBoolean = false
            if AudioObjectHasProperty(devID, &muteAddr),
               AudioObjectIsPropertySettable(devID, &muteAddr, &muteSettable) == noErr,
               muteSettable.boolValue {
                AudioObjectSetPropertyData(devID, &muteAddr, 0, nil, UInt32(MemoryLayout<UInt32>.size), &muteVal)
            }
        }
        if status == noErr {
            notifyChanged()
            return true
        }
        return false
    }

    @discardableResult
    func setDefaultOutputDevice(uid: String) -> Bool {
        guard !uid.isEmpty else { return false }
        let allIDs = Self.allOutputDeviceIDs()
        guard let target = allIDs.first(where: { Self.deviceUID(for: $0) == uid }) else {
            return false
        }
        var devID = target
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let status = AudioObjectSetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &address,
            0,
            nil,
            UInt32(MemoryLayout<AudioDeviceID>.size),
            &devID
        )
        if status == noErr {
            observeCurrentDefaultDevice()
            notifyChanged()
            return true
        }
        return false
    }

    private func notifyChanged() {
        let snap = snapshot()
        DispatchQueue.main.async { [weak self] in
            self?.onChange?(snap)
        }
    }

    private func installSystemListeners() {
        var defAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let defBlock: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            guard let self = self else { return }
            self.observeCurrentDefaultDevice()
            self.notifyChanged()
        }
        self.defaultDeviceListenerBlock = defBlock
        AudioObjectAddPropertyListenerBlock(
            AudioObjectID(kAudioObjectSystemObject),
            &defAddr,
            listenerQueue,
            defBlock
        )

        var devsAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let devsBlock: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.notifyChanged()
        }
        self.devicesListenerBlock = devsBlock
        AudioObjectAddPropertyListenerBlock(
            AudioObjectID(kAudioObjectSystemObject),
            &devsAddr,
            listenerQueue,
            devsBlock
        )
    }

    private func removeSystemListeners() {
        if let defBlock = defaultDeviceListenerBlock {
            var defAddr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDefaultOutputDevice,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            AudioObjectRemovePropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &defAddr, listenerQueue, defBlock)
            defaultDeviceListenerBlock = nil
        }
        if let devsBlock = devicesListenerBlock {
            var devsAddr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDevices,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            AudioObjectRemovePropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &devsAddr, listenerQueue, devsBlock)
            devicesListenerBlock = nil
        }
    }

    private func observeCurrentDefaultDevice() {
        let nextID = Self.defaultOutputDeviceID()
        guard nextID != observedDeviceID else { return }
        removeDeviceListeners(for: observedDeviceID)
        observedDeviceID = nextID
        guard nextID != kAudioObjectUnknown else { return }

        var volAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwareServiceDeviceProperty_VirtualMainVolume,
            mScope: kAudioDevicePropertyScopeOutput,
            mElement: kAudioObjectPropertyElementMain
        )
        if AudioObjectHasProperty(nextID, &volAddr) {
            let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
                self?.notifyChanged()
            }
            volumeListenerBlock = block
            AudioObjectAddPropertyListenerBlock(nextID, &volAddr, listenerQueue, block)
        }

        var muteAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyMute,
            mScope: kAudioDevicePropertyScopeOutput,
            mElement: kAudioObjectPropertyElementMain
        )
        if AudioObjectHasProperty(nextID, &muteAddr) {
            let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
                self?.notifyChanged()
            }
            muteListenerBlock = block
            AudioObjectAddPropertyListenerBlock(nextID, &muteAddr, listenerQueue, block)
        }
    }

    private func removeDeviceListeners(for devID: AudioDeviceID) {
        guard devID != kAudioObjectUnknown else { return }
        if let block = volumeListenerBlock {
            var volAddr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwareServiceDeviceProperty_VirtualMainVolume,
                mScope: kAudioDevicePropertyScopeOutput,
                mElement: kAudioObjectPropertyElementMain
            )
            AudioObjectRemovePropertyListenerBlock(devID, &volAddr, listenerQueue, block)
            volumeListenerBlock = nil
        }
        if let block = muteListenerBlock {
            var muteAddr = AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyMute,
                mScope: kAudioDevicePropertyScopeOutput,
                mElement: kAudioObjectPropertyElementMain
            )
            AudioObjectRemovePropertyListenerBlock(devID, &muteAddr, listenerQueue, block)
            muteListenerBlock = nil
        }
    }

    // MARK: - CoreAudio Queries

    static func defaultOutputDeviceID() -> AudioDeviceID {
        var devID = AudioDeviceID(kAudioObjectUnknown)
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let status = AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &address,
            0,
            nil,
            &size,
            &devID
        )
        return status == noErr ? devID : kAudioObjectUnknown
    }

    static func allOutputDeviceIDs() -> [AudioDeviceID] {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size) == noErr,
              size > 0 else {
            return []
        }
        let count = Int(size) / MemoryLayout<AudioDeviceID>.size
        var ids = [AudioDeviceID](repeating: kAudioObjectUnknown, count: count)
        guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size, &ids) == noErr else {
            return []
        }
        return ids.filter { hasOutputStreams(for: $0) }
    }

    static func hasOutputStreams(for devID: AudioDeviceID) -> Bool {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: kAudioDevicePropertyScopeOutput,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(devID, &address, 0, nil, &size) == noErr, size > 0 else {
            return false
        }
        let raw = UnsafeMutableRawPointer.allocate(byteCount: Int(size), alignment: MemoryLayout<AudioBufferList>.alignment)
        defer { raw.deallocate() }
        guard AudioObjectGetPropertyData(devID, &address, 0, nil, &size, raw) == noErr else {
            return false
        }
        let bufList = UnsafeMutableAudioBufferListPointer(raw.assumingMemoryBound(to: AudioBufferList.self))
        return bufList.contains { $0.mNumberChannels > 0 }
    }

    static func deviceInfo(for devID: AudioDeviceID) -> OutputDevice? {
        guard let name = deviceName(for: devID), !name.isEmpty else { return nil }
        let uid = deviceUID(for: devID) ?? String(devID)
        let transportCode = deviceTransportType(for: devID)
        let transport = transportLabel(for: transportCode)
        let isBuiltIn = (transport == "builtin")
        let (vol, canSet) = deviceVolume(for: devID)
        let muted = deviceMute(for: devID)
        return OutputDevice(
            id: devID,
            uid: uid,
            name: name,
            transport: transport,
            isBuiltIn: isBuiltIn,
            volume: vol,
            isMuted: muted,
            canSetVolume: canSet
        )
    }

    static func deviceName(for devID: AudioDeviceID) -> String? {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyDeviceNameCFString,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var cfName: Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        guard AudioObjectGetPropertyData(devID, &address, 0, nil, &size, &cfName) == noErr,
              let name = cfName?.takeUnretainedValue() else {
            return nil
        }
        return name as String
    }

    static func deviceUID(for devID: AudioDeviceID) -> String? {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyDeviceUID,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var cfUID: Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        guard AudioObjectGetPropertyData(devID, &address, 0, nil, &size, &cfUID) == noErr,
              let uid = cfUID?.takeUnretainedValue() else {
            return nil
        }
        return uid as String
    }

    static func deviceTransportType(for devID: AudioDeviceID) -> UInt32 {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyTransportType,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var transport: UInt32 = 0
        var size = UInt32(MemoryLayout<UInt32>.size)
        guard AudioObjectGetPropertyData(devID, &address, 0, nil, &size, &transport) == noErr else {
            return 0
        }
        return transport
    }

    static func transportLabel(for code: UInt32) -> String {
        switch code {
        case kAudioDeviceTransportTypeBuiltIn: return "builtin"
        case kAudioDeviceTransportTypeBluetooth, kAudioDeviceTransportTypeBluetoothLE: return "bluetooth"
        case kAudioDeviceTransportTypeUSB: return "usb"
        case kAudioDeviceTransportTypeDisplayPort, kAudioDeviceTransportTypeHDMI: return "display"
        case kAudioDeviceTransportTypeAirPlay: return "airplay"
        case kAudioDeviceTransportTypeVirtual: return "virtual"
        default: return "other"
        }
    }

    static func deviceVolume(for devID: AudioDeviceID) -> (Int?, Bool) {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioHardwareServiceDeviceProperty_VirtualMainVolume,
            mScope: kAudioDevicePropertyScopeOutput,
            mElement: kAudioObjectPropertyElementMain
        )
        guard AudioObjectHasProperty(devID, &address) else { return (nil, false) }
        var vol: Float32 = 0
        var size = UInt32(MemoryLayout<Float32>.size)
        let ok = AudioObjectGetPropertyData(devID, &address, 0, nil, &size, &vol) == noErr
        var isSettable: DarwinBoolean = false
        let canSet = (AudioObjectIsPropertySettable(devID, &address, &isSettable) == noErr) && isSettable.boolValue
        guard ok else { return (nil, canSet) }
        return (max(0, min(100, Int(round(vol * 100.0)))), canSet)
    }

    static func deviceMute(for devID: AudioDeviceID) -> Bool? {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyMute,
            mScope: kAudioDevicePropertyScopeOutput,
            mElement: kAudioObjectPropertyElementMain
        )
        guard AudioObjectHasProperty(devID, &address) else { return nil }
        var muted: UInt32 = 0
        var size = UInt32(MemoryLayout<UInt32>.size)
        guard AudioObjectGetPropertyData(devID, &address, 0, nil, &size, &muted) == noErr else {
            return nil
        }
        return muted != 0
    }
}
