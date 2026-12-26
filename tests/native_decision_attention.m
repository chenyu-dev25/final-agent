// No NSApplication, backend, real notifications or account data.
#define main final_agent_preview_main
#import "../prototype/openwork-preview/main.m"
#undef main

@interface DecisionHarness : AppDelegate
@property (nonatomic) NSUInteger count;
@property (nonatomic) NSUInteger notifications;
@end
@implementation DecisionHarness
- (void)showDecisionCount:(NSUInteger)count notify:(BOOL)notify {
    self.count = count;
    if (notify) self.notifications++;
}
@end

static NSDictionary *question(NSString *tid, int round) {
    return @{@"id":tid, @"round":@(round), @"state":@"waiting", @"needs_decision":@YES};
}

int main(void) {
    @autoreleasepool {
        DecisionHarness *h = [DecisionHarness new];
        NSDictionary *old = question(@"a", 0), *next = question(@"a", 1), *other = question(@"b", 0);
        [h absorbTasks:@[old] foreground:NO];
        [h absorbTasks:@[old] foreground:NO];
        for (NSString *state in @[@"completed", @"failed", @"stopped", @"interrupted", @"waiting"]) {
            [h absorbTasks:@[@{@"id":@"a", @"state":state, @"round":@1, @"needs_decision":@NO}] foreground:NO];
        }
        [h absorbTasks:@[old, NSNull.null, @{@"needs_decision":@YES}] foreground:NO];
        assert(h.notifications == 0 && h.count == 0);
        [h absorbTasks:@[next, other, next] foreground:NO];
        [h absorbTasks:@[next, other] foreground:NO];
        assert(h.notifications == 1 && h.count == 2);
        [h absorbTasks:@[next, other, question(@"extra", 0)] foreground:NO];
        assert(h.notifications == 1 && h.count == 3);
        [h absorbTasks:@[other] foreground:NO];
        assert(h.notifications == 1 && h.count == 1);
        [h absorbTasks:@[] foreground:NO];
        assert(h.notifications == 1 && h.count == 0);
        [h absorbTasks:@[question(@"b", 1)] foreground:YES];
        [h absorbTasks:@[question(@"b", 1)] foreground:NO];
        assert(h.notifications == 1 && h.count == 0);
        [h absorbTasks:@[question(@"b", 2)] foreground:NO];
        assert(h.notifications == 2 && h.count == 1);
        [h applicationDidBecomeActive:[NSNotification notificationWithName:NSApplicationDidBecomeActiveNotification object:h]];
        [h absorbTasks:@[question(@"b", 2)] foreground:NO];
        assert(h.notifications == 2 && h.count == 0);
        [h absorbTasks:@[question(@"c", 0)] foreground:NO];
        NSUInteger previous = h.sessionGeneration;
        [h sessionResigned:nil];
        assert(h.sessionGeneration != previous && h.count == 0);
        [h absorbTasks:@[next] foreground:NO];
        [h sessionReturned:nil];
        [h absorbTasks:@[other] foreground:NO];
        assert(h.notifications == 3 && h.count == 0);
        [h absorbTasks:@[next] foreground:NO];
        assert(h.notifications == 4 && h.count == 1);
        DecisionHarness *restart = [DecisionHarness new];
        [restart absorbTasks:@[next] foreground:NO];
        assert(restart.notifications == 0 && restart.count == 0);
    }
    return 0;
}
