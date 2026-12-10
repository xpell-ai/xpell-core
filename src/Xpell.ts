/**
 * Xpell — Core Runtime Engine
 *
 * Entry point for the Xpell runtime.
 *
 * Xpell is a real-time application platform for JavaScript,
 * providing a unified runtime for UI, data, navigation,
 * and real-time communication across browsers and devices.
 *
 * ---
 *
 * ## Core Modules
 *
 * - **XUI** — User Interface engine (HTML / CSS / DOM)
 * - **XVM** — View Manager (navigation, regions, history)
 * - **XDB** — Data engine (entities, semantics, vectors)
 * - **Wormholes** — Real-time transport and sessions
 *
 * ---
 *
 * Xpell coordinates these modules into a single,
 * deterministic runtime environment.
 *
 * Xpell turns UI, data, and AI into a live runtime.
 * 
 * @packageDocumentation
 * @file xpell.ts
 * @since 2022-07-22
 * @author Tamir Fridman
 * @copyright © 2022–present Aime Technologies. All rights reserved.
 * @license MIT
 */




/** interface */
import XCommand, { XCommandData } from "./XCommand.js"
import { _xu ,XFrameScheduler } from "./XUtils.js"
import {FPSCalc} from "./FPSCalc.js"
import { XLogger as _xlog } from "./XLogger.js"
import { _xd } from "./XData.js"
import { XDataModule } from "./XDataModule.js"
import XParser from "./XParser.js"
import { XModule, XMODULE_SKILL } from "./XModule.js"
import { setXRuntime } from "./XRuntime.js";
import { XEventManagerModule } from "./XEvenetManagerModule.js"
import { XOBJECT_SKILL } from "./XObject.js"
import { XCommandRuntime } from "./XCommandRuntime.js"
import { XError } from "./XError.js"




export const XD_FRAME_NUMBER = "engine:frame-number";
export const XD_FPS = "engine:fps";
const XD_READY_PREFIX = "system.ready.";





/**
 * @class  Xpell main engine
 */
export class XpellEngine {
    _version: string
    _engine_id: string
    _frame_number: number
    _log_rules = {
    }
    private _fps_calc: FPSCalc

    private _modules: { [name: string]: any } = {}
    private readonly _schedule_frame: XFrameScheduler;
    private _run_scheduler?: XFrameScheduler;
    private _running = false;
    private _stopped = false;
    private _run_owner?: object;
    private _run_generation = 0;
    private _frame_pending = false;
    parser: typeof XParser

    constructor(opts?: { _target_fps?: number; _schedule_frame?: XFrameScheduler }) {
        this._schedule_frame = opts?._schedule_frame ?? _xu.createDefaultScheduler(opts?._target_fps);
        this._version = "0.0.1"
        this._engine_id = _xu.guid()
        this._frame_number = 0
        this._fps_calc = new FPSCalc()
        this.parser = XParser
        this._modules = {}

        _xlog._enabled = false
        setXRuntime(this);

    }


    /**
     * @deprecated use _verbose instead
     * Enable Xpell logs to console
     */
    set verbose(val: boolean) {
        _xlog._enabled = val
    }

    /**
     * Enable Xpell logs to console
     */
    set _verbose(val: boolean) {
        _xlog._enabled = val
    }


    /**
     * Logs message to console using Xpell logger
     * make sure to enable verbose mode to see the logs
     * this method is a wrapper for XLogger.log
     * @param msg 
     * @param optionalParams
     */
    log(message?: any, ...optionalParams: any[]) {
        _xlog.log(message, ...optionalParams)
    }

    /**
     * Delay the execution of the next command
     * @param ms - delay in milliseconds
     * @returns 
     */
    async delay(ms: number) {
        return new Promise(resolve => setTimeout(resolve, ms));
    }

    private readinessKey(name: string): string {
        const key = String(name ?? "").trim();

        return key.startsWith(XD_READY_PREFIX)
            ? key
            : XD_READY_PREFIX + key;
    }

    ready(name: string, value: boolean = true): void {
        _xd.set(this.readinessKey(name), value, { source: "xpell:ready" });
    }

    notReady(name: string): void {
        _xd.set(this.readinessKey(name), false, { source: "xpell:notReady" });
    }

    isReady(name: string): boolean {
        return !!_xd.get(this.readinessKey(name));
    }



    /** 
     *  Module management
     *  Modules are the main building blocks of Xpell applications, providing specific functionality (UI, data, etc.)
     *  loadModule() is fire-and-forget.
     * Use loadModuleAsync() for deterministic startup. 
    */

    private addModule(xModule: XModule) {
        if (this._modules.hasOwnProperty(xModule._name)) {
            _xlog.log("Module " + xModule._name + " already loaded");
            return false;
        }
        this._modules[xModule._name] = xModule;
        return true;
    }

    /**
     * Loads Xpell module into the engine
     * @param {XModule} xModule 
     */
    loadModule(xModule: XModule): void {
        if (this.addModule(xModule)) {
            xModule.load()
        }
    }

    /**
     * Loads multiple module at ones
     * @param {Array<XModule>} xModulesArray 
     */
    loadModules(...xModulesArray: Array<XModule>): void {
        xModulesArray.forEach(mod => this.loadModule(mod))
    }

    async loadModuleAsync(xModule: XModule): Promise<void> {
        if (this.addModule(xModule)) {
            await xModule.load()
        }
    }

    async loadModulesAsync(...xModulesArray: Array<XModule>): Promise<void> {
        for (const mod of xModulesArray) {
            await this.loadModuleAsync(mod)
        }
    }




    /**
     * Display information about the Xpell engine to the console
     */
    info() {
        _xlog.log("Xpell information:\n- Engine Id: " + this._engine_id + "\n- Version " + this._version)
    }


    /**
    * Run textual xCommand -
    * @param {cmd} - text command
    */

    run(stringXCommand: string) {
        if (stringXCommand?.length > 2) {
            let scmd = XParser.parse(stringXCommand)
            return this.execute(scmd)
        } else {
            throw "Unable to parse Xpell command"
        }
    }

    /**
     * Execute Xpell Command 
     * @param {XCommand} 
     */
    execute(xcmd: XCommand | XCommandData): any {
        if (this._stopped) throw new XError("E_X_RUNTIME_STOPPED", "The runtime has stopped.");
        if (xcmd && xcmd._module && this._modules[xcmd._module]) {
            const result = this._modules[xcmd._module].execute(xcmd);

            if (result && typeof result.then === "function") {
                return result.then((resolved: any) =>
                    XCommandRuntime.applyOutput(xcmd, resolved)
                );
            }

            return XCommandRuntime.applyOutput(xcmd, result);
        } else {
            throw "Xpell module " + xcmd._module + " not loaded"
        }
    }



    /**
     * Main onFrame method
     * calls all the sub-modules onFrame methods (if implemented)
     */
    onFrame(): void {
        if (!this._running || this._frame_pending) return;
        const generation = this._run_generation;
        this._frame_number++;

        for (const mod of Object.keys(this._modules)) {
            if (!this._running || generation !== this._run_generation) return;
            const m = this._modules[mod];
            if (m?.onFrame && typeof m.onFrame === "function") {
                m.onFrame(this._frame_number);
            }
        }

        if (!this._running || generation !== this._run_generation) return;
        const fps = this._fps_calc.calc();

        // canonical keys (preferred)
        _xd.set(XD_FRAME_NUMBER, this._frame_number, { source: "engine" });
        _xd.set(XD_FPS, fps, { source: "engine" });

        // legacy keys (deprecated) - keep temporarily
        if (_xd._compat_legacy_keys) {
            _xd.set("frame-number", this._frame_number, { source: "engine:legacy" });
            _xd.set("fps", fps, { source: "engine:legacy" });
        }

        if (!this._running || generation !== this._run_generation) return;
        this._frame_pending = true;
        (this._run_scheduler ?? this._schedule_frame)(() => {
            if (!this._running || generation !== this._run_generation) return;
            this._frame_pending = false;
            this.onFrame();
        });

    }



    /**
     * Gets Xpell module by name
     * @param {string} moduleName - name of the loaded module
     * @returns {XModule}
     */
    getModule(moduleName: string): XModule {
        return this._modules[moduleName]
    }

    /** Whether this engine currently owns an active frame run. */
    isRunning(): boolean { return this._running; }

    /** Acquire one frame run with an optional scheduler override for that run only. */
    start(owner?: object, scheduler?: XFrameScheduler): boolean {
        if (this._running) return false;
        this._running = true;
        this._stopped = false;
        this._run_owner = owner;
        this._run_scheduler = scheduler;
        this._run_generation++;
        try {
            _xlog.log("Loading Xpell core modules...[xd, xem]")
            this.loadModule(new XDataModule() as any)
            this.loadModule(new XEventManagerModule())
            _xlog.log("Starting Xpell")
            this.onFrame()
            return true;
        } catch (error) { this.stop(owner); throw error; }
    }

    /** Stop only the matching run owner; already-started application work is not cancelled. */
    stop(owner?: object): boolean {
        if (!this._running || this._run_owner !== owner) return false;
        this._running = false;
        this._stopped = true;
        this._run_owner = undefined;
        this._run_generation++;
        this._frame_pending = false;
        const scheduler = this._run_scheduler ?? this._schedule_frame;
        this._run_scheduler = undefined;
        scheduler._cancel?.();
        return true;
    }

    getCoreSkills() {
        return [
            XMODULE_SKILL,
            XOBJECT_SKILL
        ];
    }

    getModuleSkills() {
        return Object.values(this._modules)
            .flatMap((mod: any) =>
                typeof mod.getSkillChain === "function"
                    ? mod.getSkillChain()
                    : []
            );
    }

    getSkills() {
        return {
            _runtime: {
                _engine_id: this._engine_id,
                _version: this._version
            },

            _skills: this.getCoreSkills(),

            _modules: Object.values(this._modules).map((mod: any) => ({
                _name: mod._name,
                _skills:
                    typeof mod.getSkillChain === "function"
                        ? mod.getSkillChain()
                        : [],
                _objects:
                    typeof mod.getObjectSkills === "function"
                        ? mod.getObjectSkills()
                        : []
            }))
        };
    }

}

/**
 * Xpell Engine instance
 * @public Xpell Engine instance
 */
export const Xpell = new XpellEngine()

export default Xpell


export { Xpell as _x }
export { _XUtils, XUtils, _xu, type XFrameScheduler } from "./XUtils.js"
export { XData, _xd, type XDataStore, _XData } from "./XData.js"
export { XDataModule } from "./XDataModule.js"
export { XParser } from "./XParser.js"
export { XCommand, type XCommandData, type XCommandOutputData } from "./XCommand.js"
export {
    XCommandRuntime,
    type XCommandRuntimeResolveOptions,
    type XCommandRuntimeOutputOptions,
    type XCommandOutputTarget
} from "./XCommandRuntime.js"
export { XLogger, XLogger as _xlog, _XLogger } from "./XLogger.js"
export {
    XModule,
    type XModuleData,
    // GenericModule
} from "./XModule.js"
export {
    XObject,
    XObjectPack,
    type XValue,
    type IXData,
    // type IXObjectData,
    type XDataXporter,
    type XDataXporterHandler,
    type XObjectData,
    type XObjectOnEventIndex,
    type XObjectOnEventHandler,
    type XArtifactIntent,
    type XArtifactValidationResult,
    type XArtifactStrategy
} from "./XObject.js"
export { XObjectManager } from "./XObjectManager.js"
export {
    setXEventManager,
    getXEventManager,
    _XEventManager,
    type XEventListener,
    type XEventListenerOptions,
} from "./XEventManager.js";
export { setXRuntime, getXRuntime } from "./XRuntime.js";
export { XEventManagerModule } from "./XEvenetManagerModule.js"
export { type XNanoCommandPack, type XNanoCommand } from "./XNanoCommands.js"
export { createNanoCommandWithSkill } from "./XNanoCommands.js"
export { XParams } from "./XParams.js"
export { XError, type XErrorOptions, type XErrorLevel, type XErrorMeta } from "./XError.js"
export { type XResponseData, XResponse, XResponseOK, XResponseError } from "./XProtocol.js"
export type {
    XpellSkill,
    XpellSkillType,
    XpellSkillCommand,
    XpellSkillModule,
    XpellRuntimeTestMetadata,
    XpellRuntimeTestProfileMetadata,
    XpellRuntimeTestScope,
    XpellRuntimeTestTarget
} from "./XSkills.js";
