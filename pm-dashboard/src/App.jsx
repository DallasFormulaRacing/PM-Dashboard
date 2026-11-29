// main container holding general app layout

import React from 'react';
import {Outlet, Navigate} from 'react-router-dom';
import Sidebar from '../src/components/Sidebar.jsx';
import {useAuth} from './auth/AuthContext.jsx';

// test user
const testUser = {
    name: 'Test User',
};

export default function App() {
    const { loggedIn } = useAuth();

    if (!loggedIn) {
        return <Navigate to="/login" replace/>;
    }

    return (
        <div className="app-container">
            <div className="sidebar-container">
                <Sidebar user={testUser} />
            </div>
            <div className="content-container">
                <Outlet />
            </div>
        </div>
    );
}