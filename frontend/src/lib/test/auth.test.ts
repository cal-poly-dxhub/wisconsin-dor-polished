/** @bun */
import { afterAll, beforeAll, describe, expect, mock, test } from 'bun:test';

// Capture the signOut invocation shape for each test.
type SignOutCall = { args: unknown[]; callbackType: string };
const signOutCalls: SignOutCall[] = [];
let currentUser: {
  signOut: (cb?: () => void) => void;
} | null = null;

// Mock amazon-cognito-identity-js before importing ../auth so the SUT picks
// up the mock through the module graph.
mock.module('amazon-cognito-identity-js', () => {
  class CognitoUserAttribute {
    constructor(public params: unknown) {}
  }
  class AuthenticationDetails {
    constructor(public params: unknown) {}
  }
  class CognitoUser {
    constructor(public params: unknown) {}
  }
  class CognitoUserPool {
    constructor(public params: unknown) {}
    getCurrentUser() {
      return currentUser;
    }
  }
  return {
    CognitoUserPool,
    CognitoUser,
    AuthenticationDetails,
    CognitoUserAttribute,
    CognitoUserSession: class {},
  };
});

beforeAll(() => {
  process.env.NEXT_PUBLIC_USER_POOL_ID = 'us-east-1_test';
  process.env.NEXT_PUBLIC_USER_POOL_CLIENT_ID = 'client-test';
});

afterAll(() => {
  signOutCalls.length = 0;
});

// Import after the module mock is registered.
const { signOut } = await import('../auth');

describe('signOut (lib/auth)', () => {
  test('revokes the refresh token server-side by passing a callback to CognitoUser.signOut', async () => {
    signOutCalls.length = 0;
    let resolveRevoke: (() => void) | null = null;
    currentUser = {
      signOut: (cb?: () => void) => {
        signOutCalls.push({ args: [cb], callbackType: typeof cb });
        // Simulate the async RevokeToken HTTP call: do NOT resolve immediately;
        // the SUT must wait for the callback before resolving its own promise.
        resolveRevoke = () => cb?.();
      },
    };

    const done = signOut();

    // The library received a callback (otherwise amazon-cognito-identity-js
    // skips the RevokeToken request). This is what fails on the original code,
    // which called cognitoUser.signOut() with no argument.
    expect(signOutCalls).toHaveLength(1);
    expect(signOutCalls[0].callbackType).toBe('function');

    // Resolve the simulated server call; only then should signOut() resolve.
    let resolved = false;
    void done.then(() => {
      resolved = true;
    });
    // Microtask flush before callback fires: still pending.
    await Promise.resolve();
    expect(resolved).toBe(false);

    resolveRevoke!();
    await done;
    expect(resolved).toBe(true);
  });

  test('resolves without error when there is no current user (valid no-op case)', async () => {
    signOutCalls.length = 0;
    currentUser = null;
    await expect(signOut()).resolves.toBeUndefined();
    expect(signOutCalls).toHaveLength(0);
  });
});
