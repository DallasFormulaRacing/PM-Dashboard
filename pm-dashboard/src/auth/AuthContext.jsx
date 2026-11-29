// used to manage logged in/logged out state 

import { createContext, useContext, useState } from 'react';
const AuthContext = createContext(null);

export function AuthProvider({ children }) {
    const [loggedIn, setLoggedIn] = useState(
        () => localStorage.getItem('loggedIn') === 'true'
    );

    // will be the function rewritten later for logging in process
    const login = () => {
        setLoggedIn(true);
        localStorage.setItem('loggedIn', 'true');
    };

    const logout = () => {
        setLoggedIn(false);
        localStorage.setItem('loggedIn', 'false');
    }

    return (
        <AuthContext.Provider value={{ loggedIn, login, logout }}>
            {children}
        </AuthContext.Provider>
    );
}

export const useAuth = () => {
    return useContext(AuthContext);
}