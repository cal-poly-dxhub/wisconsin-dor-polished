import {
  CognitoUserPool,
  CognitoUser,
  AuthenticationDetails,
  CognitoUserSession,
  CognitoUserAttribute,
} from 'amazon-cognito-identity-js';

let _userPool: CognitoUserPool | null = null;

function getUserPool(): CognitoUserPool {
  if (_userPool) return _userPool;

  const userPoolId = process.env.NEXT_PUBLIC_USER_POOL_ID;
  const clientId = process.env.NEXT_PUBLIC_USER_POOL_CLIENT_ID;

  if (!userPoolId) throw new Error('NEXT_PUBLIC_USER_POOL_ID is not set');
  if (!clientId) throw new Error('NEXT_PUBLIC_USER_POOL_CLIENT_ID is not set');

  _userPool = new CognitoUserPool({
    UserPoolId: userPoolId,
    ClientId: clientId,
  });

  return _userPool;
}

export const userPool = {
  get current() {
    return getUserPool();
  },
};

export interface SignUpParams {
  email: string;
  password: string;
}

export interface SignInParams {
  email: string;
  password: string;
}

export interface ConfirmSignUpParams {
  email: string;
  code: string;
}

export interface ConfirmForgotPasswordParams {
  email: string;
  code: string;
  newPassword: string;
}

export const signUp = (
  params: SignUpParams
): Promise<{ userSub: string; userConfirmed: boolean }> => {
  return new Promise((resolve, reject) => {
    const attributeList = [
      new CognitoUserAttribute({
        Name: 'email',
        Value: params.email,
      }),
    ];

    userPool.current.signUp(
      params.email,
      params.password,
      attributeList,
      [],
      (err, result) => {
        if (err) {
          reject(err);
          return;
        }
        if (!result) {
          reject(new Error('Sign up failed'));
          return;
        }
        resolve({
          userSub: result.userSub,
          userConfirmed: result.userConfirmed,
        });
      }
    );
  });
};

export const confirmSignUp = (params: ConfirmSignUpParams): Promise<void> => {
  return new Promise((resolve, reject) => {
    const cognitoUser = new CognitoUser({
      Username: params.email,
      Pool: userPool.current,
    });

    cognitoUser.confirmRegistration(params.code, true, err => {
      if (err) {
        reject(err);
        return;
      }
      resolve();
    });
  });
};

export const signIn = (params: SignInParams): Promise<CognitoUserSession> => {
  return new Promise((resolve, reject) => {
    const authenticationDetails = new AuthenticationDetails({
      Username: params.email,
      Password: params.password,
    });

    const cognitoUser = new CognitoUser({
      Username: params.email,
      Pool: userPool.current,
    });

    cognitoUser.authenticateUser(authenticationDetails, {
      onSuccess: session => {
        resolve(session);
      },
      onFailure: err => {
        reject(err);
      },
    });
  });
};

// How long sign-out waits for the server-side revoke before giving up on it.
const REVOKE_TIMEOUT_MS = 5000;

export const signOut = (revokeTimeoutMs = REVOKE_TIMEOUT_MS): Promise<void> => {
  return new Promise(resolve => {
    const cognitoUser = userPool.current.getCurrentUser();
    if (!cognitoUser) {
      resolve();
      return;
    }
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      // The no-argument form only clears the tokens in localStorage. Run it on
      // every path: when getSession() fails before the revoke (for example a
      // network error while refreshing an expired access token), the library
      // calls our callback without clearing local data, and the refresh token
      // would survive sign-out.
      cognitoUser.signOut();
      resolve();
    };
    // A hung revoke call must not leave the user stuck on the sign-out button.
    const timer = setTimeout(finish, revokeTimeoutMs);
    // Passing a callback makes amazon-cognito-identity-js call RevokeToken on
    // the Cognito server (token revocation is on by default for the
    // UserPoolClient), ending the refresh token's lifetime instead of only
    // clearing localStorage. Revoke errors are ignored: local sign-out always
    // happens.
    cognitoUser.signOut(() => finish());
  });
};

export const getCurrentSession = (): Promise<CognitoUserSession | null> => {
  return new Promise((resolve, reject) => {
    const cognitoUser = userPool.current.getCurrentUser();
    if (!cognitoUser) {
      resolve(null);
      return;
    }

    cognitoUser.getSession(
      (err: Error | null, session: CognitoUserSession | null) => {
        if (err) {
          reject(err);
          return;
        }
        if (session && session.isValid()) {
          resolve(session);
        } else {
          resolve(null);
        }
      }
    );
  });
};

export const getIdToken = async (): Promise<string | null> => {
  const session = await getCurrentSession();
  return session ? session.getIdToken().getJwtToken() : null;
};

export const forgotPassword = (email: string): Promise<void> => {
  return new Promise((resolve, reject) => {
    const cognitoUser = new CognitoUser({
      Username: email,
      Pool: userPool.current,
    });

    cognitoUser.forgotPassword({
      onSuccess: () => {
        resolve();
      },
      onFailure: err => {
        reject(err);
      },
    });
  });
};

export const confirmForgotPassword = (
  params: ConfirmForgotPasswordParams
): Promise<void> => {
  return new Promise((resolve, reject) => {
    const cognitoUser = new CognitoUser({
      Username: params.email,
      Pool: userPool.current,
    });

    cognitoUser.confirmPassword(params.code, params.newPassword, {
      onSuccess: () => {
        resolve();
      },
      onFailure: err => {
        reject(err);
      },
    });
  });
};

export const resendConfirmationCode = (email: string): Promise<void> => {
  return new Promise((resolve, reject) => {
    const cognitoUser = new CognitoUser({
      Username: email,
      Pool: userPool.current,
    });

    cognitoUser.resendConfirmationCode(err => {
      if (err) {
        reject(err);
        return;
      }
      resolve();
    });
  });
};
