// page to login to the app via discord connection
// save discord connection for the end

import React, { useEffect } from 'react';
import { useAuth } from '../auth/AuthContext.jsx';
import { useNavigate } from 'react-router-dom';
import './LoginPage.css';
import { Button } from '../components/Button.jsx';
import { FaDiscord } from "react-icons/fa";

export default function LoginPage() {

    const  {loggedIn, login} = useAuth();
    const navigate = useNavigate();

    useEffect(() => {
        if (loggedIn) {
            navigate('/', { replace: true });
        }
    }, [loggedIn, navigate]);

    return (
        <div className="login-page">
            <div className="login-container">
                <img id="logo" src="../../assets/logo.png" alt="Logo" />
                <h1>Web Dashboard</h1>
                <Button id="login-button" icon={<FaDiscord />} text="Sign in with Discord" onClick={ () => login() } />
            </div>
        </div>
    );
}