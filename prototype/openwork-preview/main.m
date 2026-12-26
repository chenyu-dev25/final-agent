#import <Cocoa/Cocoa.h>
#import <CoreText/CoreText.h>
#import <UniformTypeIdentifiers/UniformTypeIdentifiers.h>
#import <WebKit/WebKit.h>
#import <Carbon/Carbon.h>
#import <sys/socket.h>
#import <netinet/in.h>
#import <arpa/inet.h>
#import <unistd.h>
#import <string.h>

// Render only the report text, never the surrounding chat or a screenshot.
static NSData *FAReportPDF(NSArray *lines) {
    if (![lines isKindOfClass:NSArray.class] || !lines.count || lines.count > 20000) return nil;
    NSMutableAttributedString *document = [[NSMutableAttributedString alloc] init];
    for (id row in lines) {
        if (![row isKindOfClass:NSDictionary.class]) return nil;
        NSString *text = row[@"text"], *kind = row[@"kind"];
        if (![text isKindOfClass:NSString.class] || ![kind isKindOfClass:NSString.class] ||
            text.length > 2048 || document.length > 2000000) return nil;
        BOOL title = [kind isEqualToString:@"title"], heading = [kind isEqualToString:@"heading"];
        BOOL note = [kind isEqualToString:@"note"];
        NSMutableParagraphStyle *style = [[NSMutableParagraphStyle alloc] init];
        style.lineSpacing = 3;
        style.paragraphSpacingBefore = heading ? 16 : (note ? 0 : 6);
        style.paragraphSpacing = title ? 7 : 3;
        NSFont *font = [NSFont systemFontOfSize:title ? 23 : heading ? 15 : note ? 11 : 13
                                         weight:title || heading ? NSFontWeightSemibold : NSFontWeightRegular];
        NSColor *color = heading ? [NSColor colorWithSRGBRed:0.02 green:0.40 blue:0.41 alpha:1]
                                 : [NSColor colorWithWhite:note ? 0.34 : 0.1 alpha:1];
        [document appendAttributedString:[[NSAttributedString alloc] initWithString:[text stringByAppendingString:@"\n"]
            attributes:@{NSFontAttributeName:font, NSParagraphStyleAttributeName:style, NSForegroundColorAttributeName:color}]];
    }
    NSMutableData *data = [NSMutableData data];
    CGRect page = CGRectMake(0, 0, 595, 842);
    CGDataConsumerRef consumer = CGDataConsumerCreateWithCFData((__bridge CFMutableDataRef)data);
    CGContextRef pdf = CGPDFContextCreate(consumer, &page, NULL);
    CGDataConsumerRelease(consumer);
    if (!pdf) return nil;
    CTFramesetterRef setter = CTFramesetterCreateWithAttributedString((__bridge CFAttributedStringRef)document);
    CGPathRef path = CGPathCreateWithRect(CGRectInset(page, 48, 52), NULL);
    CFIndex offset = 0;
    while (offset < document.length) {
        CTFrameRef frame = CTFramesetterCreateFrame(setter, CFRangeMake(offset, 0), path, NULL);
        CFIndex length = CTFrameGetVisibleStringRange(frame).length;
        if (!length) { CFRelease(frame); break; }
        CGPDFContextBeginPage(pdf, NULL);
        CGContextSetTextMatrix(pdf, CGAffineTransformIdentity);
        CTFrameDraw(frame, pdf);
        CGPDFContextEndPage(pdf);
        CFRelease(frame);
        offset += length;
    }
    CGPathRelease(path);
    CFRelease(setter);
    CGPDFContextClose(pdf);
    CGContextRelease(pdf);
    return offset == document.length ? data : nil;
}

// Transparent strip over the top of the page: drag from the rail brand or the
// header title; the header actions and the traffic lights keep their clicks.
@interface FATitlebarDragView : NSView
@end

@implementation FATitlebarDragView
- (BOOL)acceptsFirstMouse:(NSEvent *)event { return YES; }
- (BOOL)mouseDownCanMoveWindow { return YES; }
- (BOOL)acceptsFirstResponder { return NO; }
- (void)mouseDown:(NSEvent *)event {
    [self.window performWindowDragWithEvent:event];
}
@end

@interface AppDelegate : NSObject <NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler>
@property (nonatomic, strong) NSWindow *window;
@property (nonatomic, strong) NSMutableSet<NSWindow *> *sessionWindows;
@property (nonatomic, strong) WKWebView *webView;
@property (nonatomic, strong) NSMutableDictionary<NSString *, WKWebView *> *panelTabs;
@property (nonatomic, copy) NSString *activePanelTabId;
@property (nonatomic) CGRect panelCssRect;
@property (nonatomic) BOOL panelBrowserVisible;
@property (nonatomic, strong) NSView *dragRegion;
@property (nonatomic, strong) NSTask *backendTask;
@property (nonatomic) int backendPort;
@property (nonatomic, copy) NSString *promptToken;
@property (nonatomic) NSInteger attentionRequest;
@property (nonatomic, strong) NSTimer *pollTimer;
@property (nonatomic) BOOL polling;
@property (nonatomic) BOOL sessionInactive;
@property (nonatomic) NSUInteger sessionGeneration;
@property (nonatomic, strong) NSMutableSet<NSArray *> *seenDecisions;
@property (nonatomic, strong) NSMutableSet<NSArray *> *unseenDecisions;
@property (nonatomic) EventHotKeyRef hotKeyRef;
- (void)toggleQuickActivate;
@end

static OSStatus FAHotKeyHandler(EventHandlerCallRef nextHandler, EventRef theEvent, void *userData) {
    AppDelegate *app = (__bridge AppDelegate *)userData;
    dispatch_async(dispatch_get_main_queue(), ^{
        [app toggleQuickActivate];
    });
    return noErr;
}

@implementation AppDelegate

- (int)findFreePort {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return 0;
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) { close(fd); return 0; }
    socklen_t len = sizeof(addr);
    if (getsockname(fd, (struct sockaddr *)&addr, &len) < 0) { close(fd); return 0; }
    int port = ntohs(addr.sin_port);
    close(fd);
    return port;
}

- (BOOL)canConnect:(int)port {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return NO;
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons((uint16_t)port);
    BOOL ok = connect(fd, (struct sockaddr *)&addr, sizeof(addr)) == 0;
    close(fd);
    return ok;
}

- (void)startBackend {
    NSBundle *bundle = [NSBundle mainBundle];
    NSString *backendDir = [[bundle.resourceURL URLByAppendingPathComponent:@"backend"] path];
    NSString *launcher = [backendDir stringByAppendingPathComponent:@"web.sh"];
    if (![[NSFileManager defaultManager] fileExistsAtPath:launcher]) {
        NSLog(@"Final Agent backend not bundled: %@", launcher);
        return;
    }
    int port = [self findFreePort];
    if (port <= 0) return;
    self.backendPort = port;
    self.promptToken = [NSUUID UUID].UUIDString;

    NSTask *task = [[NSTask alloc] init];
    task.launchPath = @"/bin/sh";
    task.arguments = @[launcher, @"--port", [NSString stringWithFormat:@"%d", port]];
    NSMutableDictionary *env = [NSMutableDictionary dictionaryWithDictionary:[[NSProcessInfo processInfo] environment]];
    env[@"PATH"] = @"/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin";
    env[@"PYTHONUNBUFFERED"] = @"1";
    env[@"FA_PARENT_PID"] = [NSString stringWithFormat:@"%d", getpid()];
    env[@"FA_PROMPT_TOKEN"] = self.promptToken;
    task.environment = env;
    task.currentDirectoryURL = [NSURL fileURLWithPath:backendDir isDirectory:YES];

    NSString *logName = [bundle.bundleIdentifier isEqualToString:@"local.finalagent.assistanttrial"]
        ? @"fa-assistant-trial.log" : @"final-agent-backend.log";
    NSString *logPath = [NSTemporaryDirectory() stringByAppendingPathComponent:logName];
    [[NSFileManager defaultManager] createFileAtPath:logPath contents:nil attributes:nil];
    NSFileHandle *log = [NSFileHandle fileHandleForWritingAtPath:logPath];
    [log seekToEndOfFile];
    task.standardOutput = log;
    task.standardError = log;
    @try { [task launch]; }
    @catch (NSException *e) { NSLog(@"Final Agent backend launch failed: %@", e); return; }
    self.backendTask = task;
    for (int i = 0; i < 80; i++) {
        if ([self canConnect:port]) break;
        usleep(100000);
    }
    NSLog(@"Final Agent backend: 127.0.0.1:%d", port);
}

- (void)applicationDidFinishLaunching:(NSNotification *)note {
    [self buildMenu];
    [self startBackend];

    NSRect frame = NSMakeRect(0, 0, 1440, 900);
    NSUInteger style = NSWindowStyleMaskTitled | NSWindowStyleMaskClosable |
                       NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable |
                       NSWindowStyleMaskFullSizeContentView;
    self.window = [[NSWindow alloc] initWithContentRect:frame styleMask:style
                                                backing:NSBackingStoreBuffered defer:NO];
    self.window.title = @"";
    self.window.appearance = [NSAppearance appearanceNamed:NSAppearanceNameAqua];
    self.window.titlebarAppearsTransparent = YES;
    self.window.titleVisibility = NSWindowTitleHidden;
    self.window.opaque = NO;
    self.window.backgroundColor = [NSColor clearColor];
    self.window.contentMinSize = NSMakeSize(1200, 760);
    self.window.tabbingMode = NSWindowTabbingModeDisallowed;
    self.window.releasedWhenClosed = NO;
    [self.window center];

    NSVisualEffectView *effect = [[NSVisualEffectView alloc] initWithFrame:self.window.contentView.bounds];
    if (@available(macOS 10.14, *)) {
        effect.material = NSVisualEffectMaterialSidebar;
        effect.blendingMode = NSVisualEffectBlendingModeBehindWindow;
        effect.state = NSVisualEffectStateActive;
    }
    effect.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    self.window.contentView = effect;

    WKWebViewConfiguration *config = [[WKWebViewConfiguration alloc] init];
    config.websiteDataStore = [WKWebsiteDataStore defaultDataStore];
    if (self.backendPort > 0) {
        NSString *src = [NSString stringWithFormat:
            @"window.__FA_API__ = 'http://127.0.0.1:%d';"
             "if (location.protocol === 'file:' && location.pathname.endsWith('/index.html')) "
             "window.__FA_PROMPT_TOKEN__ = '%@';", self.backendPort, self.promptToken];
        WKUserScript *script = [[WKUserScript alloc] initWithSource:src
                                                      injectionTime:WKUserScriptInjectionTimeAtDocumentStart
                                                   forMainFrameOnly:YES];
        [config.userContentController addUserScript:script];
    }
    [config.userContentController addScriptMessageHandler:self name:@"faPanel"];
    self.webView = [[WKWebView alloc] initWithFrame:effect.bounds configuration:config];
    @try { [self.webView setValue:@NO forKey:@"drawsBackground"]; } @catch (id e) {}
    if (@available(macOS 12.0, *)) self.webView.underPageBackgroundColor = [NSColor clearColor];
    self.webView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    self.webView.navigationDelegate = self;
    self.webView.UIDelegate = self;
    [effect addSubview:self.webView];

    // Multi-tab native browser pool for the right preview panel (bypasses X-Frame-Options / CSP)
    self.panelTabs = [NSMutableDictionary dictionary];
    self.activePanelTabId = nil;
    self.panelBrowserVisible = NO;

    self.dragRegion = [[FATitlebarDragView alloc] init];
    self.dragRegion.autoresizingMask = NSViewWidthSizable | NSViewMinYMargin;
    [effect addSubview:self.dragRegion];
    [self layoutDragRegion];

    [self loadPage];
    [self startWatchingTasks];
    [self registerGlobalHotKey];
    [self.window makeKeyAndOrderFront:nil];
    [NSApp activateIgnoringOtherApps:YES];
}

- (void)registerGlobalHotKey {
    EventTypeSpec spec;
    spec.eventClass = kEventClassKeyboard;
    spec.eventKind = kEventHotKeyPressed;
    InstallApplicationEventHandler(&FAHotKeyHandler, 1, &spec, (__bridge void *)self, NULL);
    EventHotKeyID hkId;
    hkId.signature = 'FAGK';
    hkId.id = 1;
    // Option + Space (⌥Space): Raycast/Spotlight-style quick summon from any app
    RegisterEventHotKey(kVK_Space, optionKey, hkId, GetApplicationEventTarget(), 0, &_hotKeyRef);
}

- (void)toggleQuickActivate {
    if (!self.window) return;
    if ([NSApp isActive] && self.window.isKeyWindow && self.window.isVisible) {
        [NSApp hide:nil];
        return;
    }
    [self.window makeKeyAndOrderFront:nil];
    [NSApp activateIgnoringOtherApps:YES];
    if (self.webView) {
        [self.webView evaluateJavaScript:@"window.__faFocusComposer && window.__faFocusComposer();" completionHandler:nil];
    }
}

- (WKWebView *)activePanelWebView {
    if (!self.activePanelTabId) return nil;
    return self.panelTabs[self.activePanelTabId];
}

- (NSString *)tabIdForPanelWebView:(WKWebView *)wv {
    for (NSString *tid in self.panelTabs) {
        if (self.panelTabs[tid] == wv) return tid;
    }
    return nil;
}

- (WKWebView *)ensurePanelTab:(NSString *)tabId {
    if (!tabId.length || !self.window) return nil;
    WKWebView *wv = self.panelTabs[tabId];
    if (wv) return wv;
    WKWebViewConfiguration *panelCfg = [[WKWebViewConfiguration alloc] init];
    panelCfg.websiteDataStore = [WKWebsiteDataStore defaultDataStore];
    wv = [[WKWebView alloc] initWithFrame:NSZeroRect configuration:panelCfg];
    wv.navigationDelegate = self;
    wv.UIDelegate = self;
    wv.hidden = YES;
    [self.window.contentView addSubview:wv positioned:NSWindowBelow relativeTo:self.dragRegion];
    self.panelTabs[tabId] = wv;
    return wv;
}

// 外部链接（target="_blank" 或普通 http/https 点击）
// 主界面外部链接默认交给系统浏览器；右侧内置浏览器里的 target="_blank" 在新标签页打开
- (WKWebView *)webView:(WKWebView *)webView
createWebViewWithConfiguration:(WKWebViewConfiguration *)configuration
   forNavigationAction:(WKNavigationAction *)navigationAction
        windowFeatures:(WKWindowFeatures *)windowFeatures {
    NSURL *url = navigationAction.request.URL;
    if (webView != self.webView) {
        if (url && ([url.scheme isEqualToString:@"http"] || [url.scheme isEqualToString:@"https"])) {
            NSData *uData = [NSJSONSerialization dataWithJSONObject:@{@"url": url.absoluteString} options:0 error:NULL];
            if (uData && self.webView) {
                NSString *json = [[NSString alloc] initWithData:uData encoding:NSUTF8StringEncoding];
                NSString *js = [NSString stringWithFormat:@"window.__faNativeOpenNewTab && window.__faNativeOpenNewTab(%@.url);", json];
                [self.webView evaluateJavaScript:js completionHandler:nil];
            } else {
                [webView loadRequest:[NSURLRequest requestWithURL:url]];
            }
        }
        return nil;
    }
    if (url && ([url.scheme isEqualToString:@"http"] || [url.scheme isEqualToString:@"https"])) {
        [[NSWorkspace sharedWorkspace] openURL:url];
    }
    return nil;
}

- (void)webView:(WKWebView *)webView
decidePolicyForNavigationAction:(WKNavigationAction *)navigationAction
decisionHandler:(void (^)(WKNavigationActionPolicy))decisionHandler {
    if (webView != self.webView) {
        decisionHandler(WKNavigationActionPolicyAllow);
        return;
    }
    NSURL *url = navigationAction.request.URL;
    if (navigationAction.navigationType == WKNavigationTypeLinkActivated && url &&
        ([url.scheme isEqualToString:@"http"] || [url.scheme isEqualToString:@"https"])) {
        [[NSWorkspace sharedWorkspace] openURL:url];
        decisionHandler(WKNavigationActionPolicyCancel);
        return;
    }
    decisionHandler(WKNavigationActionPolicyAllow);
}

- (void)layoutPanelWebView {
    if (!self.window) return;
    WKWebView *active = [self activePanelWebView];
    BOOL canShow = self.panelBrowserVisible && active != nil &&
                   self.panelCssRect.size.width >= 40 && self.panelCssRect.size.height >= 40;
    NSRect bounds = self.window.contentView.bounds;
    NSRect frame = NSZeroRect;
    if (canShow) {
        CGFloat x = self.panelCssRect.origin.x;
        CGFloat yTop = self.panelCssRect.origin.y;
        CGFloat w = self.panelCssRect.size.width;
        CGFloat h = self.panelCssRect.size.height;
        CGFloat y = NSHeight(bounds) - yTop - h;
        if (y < 0) y = 0;
        frame = NSMakeRect(x, y, w, h);
    }
    for (NSString *tid in self.panelTabs) {
        WKWebView *wv = self.panelTabs[tid];
        if (canShow && wv == active) {
            wv.frame = frame;
            wv.hidden = NO;
        } else {
            wv.hidden = YES;
        }
    }
}

- (void)pushPanelStateFor:(WKWebView *)wv loading:(BOOL)loading {
    if (!self.webView || !wv) return;
    NSString *tid = [self tabIdForPanelWebView:wv];
    if (!tid) return;
    NSDictionary *payload = @{
        @"tabId": tid,
        @"url": wv.URL.absoluteString ?: @"",
        @"title": wv.title ?: @"",
        @"loading": @(loading),
        @"canGoBack": @(wv.canGoBack),
        @"canGoForward": @(wv.canGoForward),
    };
    NSData *data = [NSJSONSerialization dataWithJSONObject:payload options:0 error:NULL];
    if (!data) return;
    NSString *json = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
    NSString *js = [NSString stringWithFormat:@"window.__faNativePanelState && window.__faNativePanelState(%@);", json];
    [self.webView evaluateJavaScript:js completionHandler:nil];
}

- (void)webView:(WKWebView *)webView didStartProvisionalNavigation:(WKNavigation *)navigation {
    if (webView != self.webView) [self pushPanelStateFor:webView loading:YES];
}

- (void)webView:(WKWebView *)webView didFinishNavigation:(WKNavigation *)navigation {
    if (webView != self.webView) [self pushPanelStateFor:webView loading:NO];
}

- (void)webView:(WKWebView *)webView didFailNavigation:(WKNavigation *)navigation withError:(NSError *)error {
    if (webView != self.webView) [self pushPanelStateFor:webView loading:NO];
}

- (void)webView:(WKWebView *)webView didFailProvisionalNavigation:(WKNavigation *)navigation withError:(NSError *)error {
    if (webView != self.webView) [self pushPanelStateFor:webView loading:NO];
}

// DSH Desktop only supports activation. Open DSH's own Web profile in a
// separate window without the FA bridge, cookies, or general-purpose scripts.
- (void)showDSH:(NSString *)address session:(NSString *)sid {
    if (![sid isKindOfClass:NSString.class] || ![address isKindOfClass:NSString.class]) return;
    if (![sid length] || [sid rangeOfString:@"^[A-Za-z0-9_-]{1,128}$" options:NSRegularExpressionSearch].length != sid.length) return;
    NSURL *url = [NSURL URLWithString:address];
    if (![url.scheme isEqual:@"http"] || ![url.host isEqual:@"127.0.0.1"] ||
        !url.port || url.port.intValue == self.backendPort || ![url.path isEqual:@"/"] ||
        ![url.query hasPrefix:@"token="] || url.user || url.password) return;
    WKWebViewConfiguration *config = [WKWebViewConfiguration new];
    config.websiteDataStore = [WKWebsiteDataStore nonPersistentDataStore];
    NSString *restore = [NSString stringWithFormat:
        @"if (location.origin === 'http://127.0.0.1:%d' && !sessionStorage.faRestored) {"
         "localStorage.setItem('dsh.sessions.current', JSON.stringify({sessionId:'%@'}));"
         "sessionStorage.faRestored = '1';}", url.port.intValue, sid];
    [config.userContentController addUserScript:[[WKUserScript alloc] initWithSource:restore
        injectionTime:WKUserScriptInjectionTimeAtDocumentStart forMainFrameOnly:YES]];
    WKWebView *view = [[WKWebView alloc] initWithFrame:NSZeroRect configuration:config];
    NSWindow *window = [[NSWindow alloc] initWithContentRect:NSMakeRect(0, 0, 1080, 740)
        styleMask:NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable |
                  NSWindowStyleMaskResizable backing:NSBackingStoreBuffered defer:NO];
    window.releasedWhenClosed = NO;
    window.title = @"DeepSeek Harness";
    window.contentView = view;
    [window center];
    if (!self.sessionWindows) self.sessionWindows = [NSMutableSet set];
    [self.sessionWindows addObject:window];
    [[NSNotificationCenter defaultCenter] addObserver:self selector:@selector(sessionWindowClosed:)
        name:NSWindowWillCloseNotification object:window];
    [window makeKeyAndOrderFront:nil];
    [view loadRequest:[NSURLRequest requestWithURL:url]];
}

- (void)sessionWindowClosed:(NSNotification *)notification {
    [[NSNotificationCenter defaultCenter] removeObserver:self name:NSWindowWillCloseNotification object:notification.object];
    [self.sessionWindows removeObject:notification.object];
}

- (void)userContentController:(WKUserContentController *)userContentController
      didReceiveScriptMessage:(WKScriptMessage *)message {
    if (![message.name isEqualToString:@"faPanel"]) return;
    if (![message.body isKindOfClass:[NSDictionary class]]) return;
    NSDictionary *body = (NSDictionary *)message.body;
    NSString *action = [body[@"action"] isKindOfClass:[NSString class]] ? body[@"action"] : @"";
    NSString *tabId = [body[@"tabId"] isKindOfClass:[NSString class]] ? body[@"tabId"] : nil;
    if ([action isEqualToString:@"exportWorkReport"]) {
        NSURL *index = [NSBundle.mainBundle.resourceURL URLByAppendingPathComponent:@"index.html"];
        if (message.webView != self.webView || !message.frameInfo.isMainFrame ||
            ![self.webView.URL.path isEqualToString:index.path] || !self.webView.URL.isFileURL ||
            self.window.attachedSheet) return;
        NSSavePanel *panel = [NSSavePanel savePanel];
        panel.allowedContentTypes = @[UTTypePDF];
        NSDateFormatter *date = [[NSDateFormatter alloc] init];
        date.dateFormat = @"yyyy-MM-dd";
        NSString *title = [body[@"period"] isEqual:@"周报"] ? @"工作周报" : @"工作日报";
        panel.nameFieldStringValue = [NSString stringWithFormat:@"%@-%@.pdf", title, [date stringFromDate:NSDate.date]];
        [panel beginSheetModalForWindow:self.window completionHandler:^(NSModalResponse result) {
            if (result != NSModalResponseOK) return;
            NSData *data = FAReportPDF(body[@"lines"]);
            NSError *failure = nil;
            if (!data || ![data writeToURL:panel.URL options:NSDataWritingAtomic error:&failure]) {
                NSAlert *alert = [[NSAlert alloc] init];
                alert.messageText = @"未能导出工作总结";
                alert.informativeText = failure.localizedDescription ?: @"请检查报告内容后重试。";
                [alert beginSheetModalForWindow:self.window completionHandler:nil];
            } else {
                [self.webView evaluateJavaScript:@"window.dispatchEvent(new Event('fa-report-saved'))" completionHandler:nil];
            }
        }];
        return;
    }
    if ([action isEqualToString:@"openDSH"]) {
        if (message.webView == self.webView && message.frameInfo.isMainFrame && self.webView.URL.isFileURL)
            [self showDSH:body[@"url"] session:body[@"session"]];
        return;
    }
    if ([action isEqualToString:@"startDrag"]) {
        NSEvent *ev = [NSApp currentEvent];
        if (self.window && ev) {
            [self.window performWindowDragWithEvent:ev];
        }
        return;
    }
    if ([action isEqualToString:@"sync"]) {
        BOOL visible = [body[@"visible"] boolValue];
        CGFloat x = [body[@"x"] doubleValue];
        CGFloat y = [body[@"y"] doubleValue];
        CGFloat w = [body[@"w"] doubleValue];
        CGFloat h = [body[@"h"] doubleValue];
        if (tabId.length) self.activePanelTabId = tabId;
        self.panelBrowserVisible = visible;
        self.panelCssRect = CGRectMake(x, y, w, h);
        [self layoutPanelWebView];
        return;
    }
    if ([action isEqualToString:@"activateTab"]) {
        self.activePanelTabId = tabId;
        [self layoutPanelWebView];
        WKWebView *active = [self activePanelWebView];
        if (active) [self pushPanelStateFor:active loading:active.isLoading];
        return;
    }
    if ([action isEqualToString:@"closeTab"]) {
        if (tabId.length && self.panelTabs[tabId]) {
            WKWebView *wv = self.panelTabs[tabId];
            [wv stopLoading];
            [wv removeFromSuperview];
            [self.panelTabs removeObjectForKey:tabId];
            if ([self.activePanelTabId isEqualToString:tabId]) {
                self.activePanelTabId = nil;
            }
            [self layoutPanelWebView];
        }
        return;
    }
    if ([action isEqualToString:@"navigate"]) {
        NSString *raw = [body[@"url"] isKindOfClass:[NSString class]] ? body[@"url"] : @"";
        raw = [raw stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        if (raw.length == 0) return;
        NSString *tid = tabId.length ? tabId : (self.activePanelTabId ?: @"tab-1");
        self.activePanelTabId = tid;
        WKWebView *wv = [self ensurePanelTab:tid];
        if (!wv) return;
        if ([raw hasPrefix:@"/"] || [raw hasPrefix:@"~"] || [raw hasPrefix:@"file://"]) {
            NSURL *fileURL = [raw hasPrefix:@"file://"]
                ? [NSURL URLWithString:raw]
                : [NSURL fileURLWithPath:[raw stringByExpandingTildeInPath]];
            if (fileURL && fileURL.isFileURL) {
                [wv loadFileURL:fileURL allowingReadAccessToURL:[fileURL URLByDeletingLastPathComponent]];
                [self layoutPanelWebView];
                [self pushPanelStateFor:wv loading:YES];
            }
            return;
        }
        if (![raw hasPrefix:@"http://"] && ![raw hasPrefix:@"https://"]) {
            if ([raw hasPrefix:@"localhost"] || [raw hasPrefix:@"127.0.0.1"]) {
                raw = [@"http://" stringByAppendingString:raw];
            } else {
                raw = [@"https://" stringByAppendingString:raw];
            }
        }
        NSURL *url = [NSURL URLWithString:raw];
        if (url) {
            [wv loadRequest:[NSURLRequest requestWithURL:url]];
            [self layoutPanelWebView];
            [self pushPanelStateFor:wv loading:YES];
        }
        return;
    }
    if ([action isEqualToString:@"back"]) {
        WKWebView *active = [self activePanelWebView];
        if (active.canGoBack) [active goBack];
        return;
    }
    if ([action isEqualToString:@"forward"]) {
        WKWebView *active = [self activePanelWebView];
        if (active.canGoForward) [active goForward];
        return;
    }
    if ([action isEqualToString:@"reload"]) {
        [[self activePanelWebView] reload];
        return;
    }
    if ([action isEqualToString:@"openExternal"]) {
        NSString *raw = [body[@"url"] isKindOfClass:[NSString class]] ? body[@"url"] : @"";
        NSURL *url = nil;
        if ([raw hasPrefix:@"/"] || [raw hasPrefix:@"~"]) {
            url = [NSURL fileURLWithPath:[raw stringByExpandingTildeInPath]];
        } else {
            url = raw.length ? [NSURL URLWithString:raw] : [self activePanelWebView].URL;
        }
        if (url && ([url.scheme isEqualToString:@"http"] || [url.scheme isEqualToString:@"https"] || url.isFileURL)) {
            [[NSWorkspace sharedWorkspace] openURL:url];
        }
        return;
    }
}

- (void)showDecisionCount:(NSUInteger)count notify:(BOOL)notify {
    if ((!count || notify) && self.attentionRequest) {
        [NSApp cancelUserAttentionRequest:self.attentionRequest];
        self.attentionRequest = 0;
    }
    [NSApp.dockTile setBadgeLabel:count ? @(count).stringValue : @""];
    [NSApp.dockTile display];
    // 一批新问题只轻跳一次。角标未清空时只更新数字。
    if (notify) {
        self.attentionRequest = [NSApp requestUserAttention:NSInformationalRequest];
    }
}

- (void)clearAttention {
    [self.unseenDecisions removeAllObjects];
    [self showDecisionCount:0 notify:NO];
}

- (void)sessionResigned:(NSNotification *)note {
    self.sessionInactive = YES;
    self.sessionGeneration++;
    self.seenDecisions = nil;
    [self clearAttention];
}

- (void)sessionReturned:(NSNotification *)note {
    self.sessionInactive = NO;
}

// WebView 在后台会被节流。原生层只跟踪服务端确认需要人答复的问题。
- (void)startWatchingTasks {
    NSNotificationCenter *center = NSWorkspace.sharedWorkspace.notificationCenter;
    [center addObserver:self selector:@selector(sessionResigned:)
                   name:NSWorkspaceSessionDidResignActiveNotification object:nil];
    [center addObserver:self selector:@selector(sessionReturned:)
                   name:NSWorkspaceSessionDidBecomeActiveNotification object:nil];
    self.pollTimer = [NSTimer scheduledTimerWithTimeInterval:1.5 target:self
                                                    selector:@selector(pollTasks) userInfo:nil repeats:YES];
    self.pollTimer.tolerance = 0.5;
    [self pollTasks];
}

- (void)pollTasks {
    if (self.backendPort <= 0 || self.sessionInactive || self.polling) return;
    self.polling = YES;
    NSUInteger generation = self.sessionGeneration;
    NSString *url = [NSString stringWithFormat:@"http://127.0.0.1:%d/api/tasks.json", self.backendPort];
    NSMutableURLRequest *req = [NSMutableURLRequest requestWithURL:[NSURL URLWithString:url]];
    req.cachePolicy = NSURLRequestReloadIgnoringLocalCacheData;
    req.timeoutInterval = 3;
    [[[NSURLSession sharedSession] dataTaskWithRequest:req
        completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
            NSDictionary *json = data && !err ? [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL] : nil;
            NSArray *tasks = [json isKindOfClass:[NSDictionary class]] ? json[@"tasks"] : nil;
            dispatch_async(dispatch_get_main_queue(), ^{
                self.polling = NO;
                if (generation == self.sessionGeneration && [tasks isKindOfClass:NSArray.class])
                    [self absorbTasks:tasks foreground:[NSApp isActive]];
            });
        }] resume];
}

- (void)absorbTasks:(NSArray *)tasks foreground:(BOOL)foreground {
    if (self.sessionInactive) return;
    NSMutableSet<NSArray *> *pending = [NSMutableSet set];
    for (NSDictionary *t in tasks) {
        if (![t isKindOfClass:NSDictionary.class] || ![t[@"needs_decision"] isEqual:@YES]) continue;
        NSString *tid = t[@"id"];
        NSNumber *round = t[@"round"];
        if (![tid isKindOfClass:NSString.class] || !tid.length || ![round isKindOfClass:NSNumber.class]) continue;
        // Engine.await_answer 每个任务每轮至多暂停一次。无需记录、打印或持久化问题原文。
        [pending addObject:@[tid, round]];
    }
    if (!self.seenDecisions) {
        // 启动或切回 macOS 账号时，以已有问题作为基线，不补发旧提醒。
        self.seenDecisions = pending;
        self.unseenDecisions = [NSMutableSet set];
        return;
    }
    NSUInteger previousCount = self.unseenDecisions.count;
    [self.unseenDecisions intersectSet:pending];
    [pending minusSet:self.seenDecisions];
    [self.seenDecisions unionSet:pending];
    BOOL notify = !foreground && !self.unseenDecisions.count && pending.count;
    if (!foreground) [self.unseenDecisions unionSet:pending];
    if (notify || previousCount != self.unseenDecisions.count)
        [self showDecisionCount:self.unseenDecisions.count notify:notify];
}

- (void)applicationDidBecomeActive:(NSNotification *)note {
    [self clearAttention];
}

- (void)buildMenu {
    NSMenu *mainMenu = [[NSMenu alloc] init];
    NSString *appName = [NSBundle.mainBundle objectForInfoDictionaryKey:@"CFBundleDisplayName"] ?: NSProcessInfo.processInfo.processName;
    NSMenuItem *appItem = [[NSMenuItem alloc] initWithTitle:appName action:nil keyEquivalent:@""];
    [mainMenu addItem:appItem];
    NSMenu *appMenu = [[NSMenu alloc] initWithTitle:appName];
    appItem.submenu = appMenu;
    [appMenu addItem:[[NSMenuItem alloc] initWithTitle:[@"退出 " stringByAppendingString:appName] action:@selector(terminate:) keyEquivalent:@"q"]];
    [appMenu addItem:[NSMenuItem separatorItem]];
    [appMenu addItem:[[NSMenuItem alloc] initWithTitle:@"Hide" action:@selector(hide:) keyEquivalent:@"h"]];

    NSMenuItem *editItem = [[NSMenuItem alloc] initWithTitle:@"Edit" action:nil keyEquivalent:@""];
    [mainMenu addItem:editItem];
    NSMenu *editMenu = [[NSMenu alloc] initWithTitle:@"Edit"];
    editItem.submenu = editMenu;
    [editMenu addItem:[[NSMenuItem alloc] initWithTitle:@"Undo" action:@selector(undo:) keyEquivalent:@"z"]];
    [editMenu addItem:[[NSMenuItem alloc] initWithTitle:@"Redo" action:@selector(redo:) keyEquivalent:@"Z"]];
    [editMenu addItem:[NSMenuItem separatorItem]];
    [editMenu addItem:[[NSMenuItem alloc] initWithTitle:@"Cut" action:@selector(cut:) keyEquivalent:@"x"]];
    [editMenu addItem:[[NSMenuItem alloc] initWithTitle:@"Copy" action:@selector(copy:) keyEquivalent:@"c"]];
    [editMenu addItem:[[NSMenuItem alloc] initWithTitle:@"Paste" action:@selector(paste:) keyEquivalent:@"v"]];
    [editMenu addItem:[[NSMenuItem alloc] initWithTitle:@"Select All" action:@selector(selectAll:) keyEquivalent:@"a"]];
    NSApp.mainMenu = mainMenu;
}

- (void)layoutDragRegion {
    if (!self.window || !self.dragRegion) return;
    NSRect bounds = self.window.contentView.bounds;
    // The header delegates empty-space drags to startDrag. Keep the native hit
    // region in the top inset, clear of the model and task buttons when collapsed.
    self.dragRegion.frame = NSMakeRect(84, NSHeight(bounds) - 8, MAX(0, NSWidth(bounds) - 92), 8);
}

- (void)windowDidResize:(NSNotification *)note {
    if (!self.window) return;
    if (self.webView) self.webView.frame = self.window.contentView.bounds;
    [self layoutDragRegion];
    [self layoutPanelWebView];
}

- (void)loadPage {
    NSBundle *bundle = [NSBundle mainBundle];
    NSURL *resources = bundle.resourceURL;
    if (!resources.isFileURL) return;
    NSURL *index = [resources URLByAppendingPathComponent:@"index.html"];
    if (![[NSFileManager defaultManager] fileExistsAtPath:index.path]) return;
    if ([NSProcessInfo.processInfo.arguments containsObject:@"--runtime-checks"]) {
        NSURLComponents *parts = [NSURLComponents componentsWithURL:index resolvingAgainstBaseURL:NO];
        parts.fragment = @"runtime-checks";
        index = parts.URL;
    }
    [self.webView loadFileURL:index allowingReadAccessToURL:resources];
}

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender { return YES; }
- (void)applicationWillTerminate:(NSNotification *)notification {
    [self.pollTimer invalidate];
    [NSWorkspace.sharedWorkspace.notificationCenter removeObserver:self];
    [self sessionResigned:notification];
    if (self.backendTask && self.backendTask.isRunning) {
        [self.backendTask terminate];
        [self.backendTask waitUntilExit];
    }
}

@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSApplication *app = [NSApplication sharedApplication];
        AppDelegate *delegate = [[AppDelegate alloc] init];
        app.delegate = delegate;
        [app setActivationPolicy:NSApplicationActivationPolicyRegular];
        [app run];
    }
    return 0;
}
